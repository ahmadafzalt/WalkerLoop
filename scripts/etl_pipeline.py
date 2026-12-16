"""
ETL pipeline for the KW Micro-Climate Navigator.

Stages
------
1. osm       : download the OSM walking network for Kitchener and Waterloo with
               osmnx, merge, and load `nodes` / `edges` (EPSG:4326).
2. layers    : page every municipal ArcGIS layer (canopy, street trees, water,
               trails, trail counters) into the staging tables (EPSG:26917).
3. weights   : compute canopy_pct, water_proximity_m, is_trail, trail_priority,
               winter_maintained, pedestrian_volume, crowd_index and (optional)
               Sentinel-2 NDVI canopy on `edges` with PostGIS.

Re-run controls
---------------
ETL_SKIP_OSM / ETL_SKIP_LAYERS / ETL_SKIP_WEIGHTS = 1   skip a whole stage
ETL_LAYERS=counter_locations,counter_counts            only these layer steps
                                                       (only their tables are truncated)
ETL_WEIGHT_STAGES=crowd                                only these weight stages
                                                       (canopy | water | trails | crowd | sentinel)
STREETLIGHT_DIR=/app/data/streetlight                  where StreetLight exports live
SENTINEL_DIR=/app/data/sentinel                        leaf-on NDVI GeoTIFF cache
"""

from __future__ import annotations

import glob
import logging
import os
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import geopandas as gpd
import numpy as np
import osmnx as ox
import pandas as pd
import requests
import shapely
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(message)s",
    datefmt="%H:%M:%S",
    stream=sys.stdout,
)
LOG = logging.getLogger("etl")

DATABASE_URL = os.environ.get(
    "DATABASE_URL", "postgresql://navigator:navigator@localhost:5432/navigator"
)
METRIC_SRID = 26917  # NAD83 / UTM zone 17N, native CRS of the municipal layers
WGS84 = 4326
PLACES = ["Kitchener, Ontario, Canada", "Waterloo, Ontario, Canada"]

# osmnx's built-in "walk" filter drops every highway=cycleway way. In KW the
# major multi-use trails (Iron Horse, Laurel, Walter Bean, Spurline, Henry
# Sturm: ~166 km) are tagged exactly that, mostly with foot=designated, so a
# pedestrian graph without them has no trails to route onto. This is the walk
# filter with "cycleway" removed from the exclusion list; foot=no still drops
# bike-only cycle tracks. A custom filter replaces osmnx's default access
# clause too, so access=private has to be excluded here.
WALK_PLUS_TRAILS_FILTER = (
    '["highway"]["area"!~"yes"]["access"!~"private"]'
    '["highway"!~"abandoned|bus_guideway|construction|motor|no|planned|platform|proposed|raceway|razed"]'
    '["foot"!~"no"]["service"!~"private"]["sidewalk"!~"separate"]'
)

KITCHENER = "https://services1.arcgis.com/qAo1OsXi67t7XgmS/arcgis/rest/services"
WATERLOO = "https://services.arcgis.com/ZpeBVw5o1kjit7LT/arcgis/rest/services"
REGION_PROXY = "https://utility.arcgis.com/usrsvcs/servers"

# A URL may point at a FeatureServer root (first layer is used), at a layer, or
# at a layer's /query endpoint.
SOURCES = {
    # Shade
    "canopy_kitchener": f"{KITCHENER}/Tree_Canopy_2019/FeatureServer/1",
    # Regional Official Plan designated woodlands (954 polygons, 161 km2);
    # the only authoritative tree-cover polygons that exist for Waterloo.
    "woodlands_region": (
        f"{REGION_PROXY}/1ffdc91a2bab4c558155212fe535794d"
        "/rest/services/OpenData/OpenData/MapServer/30"
    ),
    "trees_kitchener": f"{KITCHENER}/Tree_Inventory/FeatureServer",
    "trees_waterloo": f"{WATERLOO}/Street_Tree_Inventory/FeatureServer",
    # Water
    "water_waterloo": f"{WATERLOO}/WaterFeatures_WaterBodies/FeatureServer",
    "water_kitchener": f"{KITCHENER}/River_Creeks_Ponds_and_Lakes/FeatureServer",
    "creeks_region": (
        f"{REGION_PROXY}/1ffdc91a2bab4c558155212fe535794d"
        "/rest/services/OpenData/OpenData/MapServer/7"
    ),
    # Trails
    "trails_waterloo_pathways": f"{WATERLOO}/Trails_and_Pathways/FeatureServer",
    "trails_waterloo_major": f"{WATERLOO}/MajorActiveTransportationRoutes/FeatureServer",
    "trails_kitchener": f"{KITCHENER}/Trails/FeatureServer",
    "trails_region": (
        f"{REGION_PROXY}/32365c5c24d240fb9a5aed926a5d7a9f"
        "/rest/services/OpenData/OpenData/MapServer/8"
    ),
    # Crowds (City of Waterloo only)
    "counter_locations": f"{WATERLOO}/EcoCounters/FeatureServer",
    "counter_counts": f"{WATERLOO}/City_of_Waterloo_Trail_Counter_Data/FeatureServer",
}

# Thresholds used by the weight SQL (metres unless noted).
# Half-width of the strip over which canopy is measured: the road half-width
# (3.5-5 m) plus boulevard and sidewalk. A path through woods measures the
# same over line or corridor (LiDAR: 0.149 vs 0.151); a street does not.
CANOPY_CORRIDOR_M = 8
WATER_SEARCH_M = 500    # beyond this water_proximity_m is NULL
TRAIL_MATCH_M = 12      # OSM centreline to trail centreline tolerance, any way type
# Municipal trail centrelines are sometimes digitised 12-25 m off the OSM
# path (corridor centre vs. paved surface, or a trail beside a road). Path-type
# OSM ways (not sidewalks) may match within this wider tolerance; roads may not,
# so a street running parallel to a trail is never flagged.
TRAIL_MATCH_WIDE_M = 20
PATH_HIGHWAYS = "(path|cycleway|footway|track|bridleway|pedestrian|steps)"
TRAIL_MIN_FRACTION = 0.5

# Busyness. An EcoCounter measures one cross-section of a trail; the counted
# flow persists along the corridor and spills onto nearby streets, so each edge
# takes the nearest sensor's average daily pedestrian count scaled by a plateau
# + linear-decay kernel: full value within COUNTER_PLATEAU_M, zero at the reach.
COUNTER_PLATEAU_M = 150
COUNTER_REACH_TRAIL_M = 800    # edges flagged is_trail (same corridor)
COUNTER_REACH_STREET_M = 250   # everything else (trailhead spill-over)
COUNTER_MIN_SAMPLE_DAYS = 30   # ignore sensors with less usable history
COUNTER_MIN_HOURS_PER_DAY = 20 # a day with fewer hourly rows is incomplete
# StreetLight segment volumes are matched centreline-to-centreline.
STREETLIGHT_MATCH_M = 25
STREETLIGHT_VOLUME_SCALE = float(os.environ.get("STREETLIGHT_VOLUME_SCALE", "1.0"))
STREETLIGHT_DIR = os.environ.get("STREETLIGHT_DIR", "/app/data/streetlight")
# people/day that maps to crowd_index = 1.0. Silver Lake Bridge on the Laurel
# Trail (~690/day) is the busiest sensor in Waterloo, so it saturates.
CROWD_REF_PED_PER_DAY = 600.0


# ---------------------------------------------------------------------------
# ArcGIS REST client
# ---------------------------------------------------------------------------


class ArcGISLayer:
    """Pages through an ArcGIS FeatureServer / MapServer layer."""

    def __init__(self, url: str, session: requests.Session):
        self.session = session
        self.layer_url = self._resolve(url)
        self.meta = self._get(self.layer_url, {"f": "json"})
        self.name = self.meta.get("name", self.layer_url)
        self.page_size = int(self.meta.get("maxRecordCount") or 1000)
        self.oid_field = self.meta.get("objectIdField") or next(
            (
                f["name"]
                for f in self.meta.get("fields", [])
                if f.get("type") == "esriFieldTypeOID"
            ),
            "OBJECTID",
        )
        self.is_table = self.meta.get("type") == "Table" or not self.meta.get(
            "geometryType"
        )
        adv = self.meta.get("advancedQueryCapabilities") or {}
        self.supports_pagination = bool(adv.get("supportsPagination", False))

    # -- helpers -----------------------------------------------------------

    def _get(self, url: str, params: dict) -> dict:
        last_exc: Exception | None = None
        for attempt in range(6):
            try:
                resp = self.session.get(url, params=params, timeout=180)
                resp.raise_for_status()
                data = resp.json()
                if isinstance(data, dict) and "error" in data:
                    raise RuntimeError(f"ArcGIS error: {data['error']}")
                return data
            except (requests.RequestException, ValueError, RuntimeError) as exc:
                last_exc = exc
                wait = 2**attempt
                LOG.warning("request failed (%s); retrying in %ss", exc, wait)
                time.sleep(wait)
        raise RuntimeError(f"gave up on {url}: {last_exc}")

    def _resolve(self, url: str) -> str:
        url = url.rstrip("/")
        if url.endswith("/query"):
            url = url[: -len("/query")]
        if url.rsplit("/", 1)[-1].isdigit():
            return url
        root = self._get(url, {"f": "json"})
        entries = (root.get("layers") or []) + (root.get("tables") or [])
        if not entries:
            raise RuntimeError(f"no layers found under {url}")
        return f"{url}/{entries[0]['id']}"

    def _query(self, extra: dict) -> dict:
        params = {
            "where": "1=1",
            "outFields": "*",
            "returnGeometry": "false" if self.is_table else "true",
            "outSR": WGS84,
            "f": "json" if self.is_table else "geojson",
        }
        params.update(extra)
        return self._get(f"{self.layer_url}/query", params)

    def _frame(self, data: dict) -> pd.DataFrame | gpd.GeoDataFrame:
        features = data.get("features") or []
        if self.is_table:
            return pd.DataFrame([f.get("attributes", {}) for f in features])
        gdf = gpd.GeoDataFrame.from_features(features, crs=f"EPSG:{WGS84}")
        gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty]
        return gdf

    # -- iteration ---------------------------------------------------------

    def iter_frames(self) -> Iterator[pd.DataFrame | gpd.GeoDataFrame]:
        if self.supports_pagination:
            yield from self._iter_offset()
        else:
            yield from self._iter_by_oid()

    def _iter_offset(self) -> Iterator[pd.DataFrame]:
        offset = 0
        while True:
            data = self._query(
                {
                    "resultOffset": offset,
                    "resultRecordCount": self.page_size,
                    "orderByFields": self.oid_field,
                }
            )
            features = data.get("features") or []
            if not features:
                return
            yield self._frame(data)
            exceeded = data.get("exceededTransferLimit") or (
                data.get("properties") or {}
            ).get("exceededTransferLimit")
            if len(features) < self.page_size and not exceeded:
                return
            offset += len(features)

    def _iter_by_oid(self) -> Iterator[pd.DataFrame]:
        ids = self._get(
            f"{self.layer_url}/query",
            {"where": "1=1", "returnIdsOnly": "true", "f": "json"},
        ).get("objectIds") or []
        ids = sorted(ids)
        for i in range(0, len(ids), self.page_size):
            chunk = ids[i : i + self.page_size]
            data = self._query({"objectIds": ",".join(map(str, chunk))})
            yield self._frame(data)


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------


def pick_column(df: pd.DataFrame, *needles: str) -> str | None:
    """First column whose upper-cased name contains any of the needles."""
    for needle in needles:
        for col in df.columns:
            if needle in str(col).upper():
                return col
    return None


FALSY_TOKENS = {
    "", "N", "NO", "NONE", "NOT MAINTAINED", "NOT CLEARED", "0", "FALSE", "NULL",
    "NA", "N/A", "UNKNOWN", "NOT APPLICABLE",
}


def to_bool_series(s: pd.Series) -> pd.Series:
    """Loose text/number -> bool. Unknown-ish tokens become False, nulls stay None.

    Phrases opening with "no" / "not" are negative as well: Waterloo's
    CLEARED_BY says "No winter maintenance" on a third of its pathways.
    """

    def conv(v):
        if pd.isna(v):
            return None
        if isinstance(v, (bool, np.bool_)):
            return bool(v)
        if isinstance(v, (int, float, np.integer, np.floating)):
            return bool(v)
        token = str(v).strip().upper()
        return token not in FALSY_TOKENS and not token.startswith(("NO ", "NOT "))

    return s.map(conv).astype("object")


def norm_id_series(s: pd.Series) -> pd.Series:
    """Normalise join keys so 12, 12.0 and '12' all become '12'."""

    def conv(v):
        if pd.isna(v):
            return None
        if isinstance(v, (int, np.integer)):
            return str(int(v))
        if isinstance(v, (float, np.floating)):
            return str(int(v)) if float(v).is_integer() else str(v)
        text_v = str(v).strip()
        try:
            f = float(text_v)
            return str(int(f)) if f.is_integer() else text_v
        except ValueError:
            return text_v

    return s.map(conv).astype("string")


def contains_any(s: pd.Series, *tokens: str) -> pd.Series:
    up = s.astype("string").str.upper().fillna("")
    mask = pd.Series(False, index=s.index)
    for t in tokens:
        mask |= up.str.contains(t, regex=False)
    return mask


def write_gdf(gdf: gpd.GeoDataFrame, table: str, engine: Engine, columns: list[str]) -> int:
    if gdf.empty:
        return 0
    gdf = gdf.to_crs(epsg=METRIC_SRID)
    out = gdf[columns + [gdf.geometry.name]].rename_geometry("geom")
    out.to_postgis(table, engine, if_exists="append", index=False, chunksize=5000)
    return len(out)


def truncate(engine: Engine, *tables: str) -> None:
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {', '.join(tables)} RESTART IDENTITY CASCADE"))


def run_sql(engine: Engine, label: str, sql: str, **params) -> None:
    t0 = time.perf_counter()
    with engine.begin() as conn:
        conn.execute(text(sql), params)
    LOG.info("  %-32s %6.1fs", label, time.perf_counter() - t0)


# ---------------------------------------------------------------------------
# Stage 1: OSM walking network
# ---------------------------------------------------------------------------


def flatten_tag(v: object) -> str | None:
    """OSM tags on simplified edges may be lists (merged ways); join them."""
    if isinstance(v, (list, tuple, set)):
        vals = sorted({str(x) for x in v if x is not None})
        return ";".join(vals) if vals else None
    if v is None or (isinstance(v, float) and np.isnan(v)):
        return None
    return str(v)


# Public Overpass servers. overpass-api.de is often at capacity and answers
# 502/504; the mirrors serve the same OSM data. OVERPASS_URLS (comma-separated)
# overrides the list, e.g. to point at a local instance.
OVERPASS_URLS = [u.strip() for u in os.environ.get("OVERPASS_URLS", "").split(",") if u.strip()] or [
    "https://overpass-api.de/api",
    "https://overpass.kumi.systems/api",
    "https://overpass.private.coffee/api",
    "https://maps.mail.ru/osm/tools/overpass/api",
]
OVERPASS_ROUNDS = 6        # passes over the whole server list
OVERPASS_BACKOFF_S = 30    # wait before the second pass, doubled for each later one
OVERPASS_BACKOFF_MAX_S = 300


def overpass_call(label: str, fn):
    """Run an osmnx download, trying every Overpass server, with backoff between passes."""
    from osmnx._errors import InsufficientResponseError, ResponseStatusCodeError

    last: Exception | None = None
    for rnd in range(OVERPASS_ROUNDS):
        for url in OVERPASS_URLS:
            ox.settings.overpass_url = url
            # Only the main server publishes the /status slot endpoint osmnx polls.
            ox.settings.overpass_rate_limit = "overpass-api.de" in url
            try:
                return fn()
            # A broken mirror can answer 200 with an HTML error page: InsufficientResponseError.
            except (ResponseStatusCodeError, InsufficientResponseError, requests.RequestException) as exc:
                last = exc
                LOG.warning("  %s via %s failed: %s", label, url, str(exc).splitlines()[0][:160])
        if rnd < OVERPASS_ROUNDS - 1:
            wait = min(OVERPASS_BACKOFF_MAX_S, OVERPASS_BACKOFF_S * 2**rnd)
            LOG.info("  every Overpass server failed; trying again in %ds", wait)
            time.sleep(wait)
    raise RuntimeError(f"{label}: every Overpass server failed") from last


def load_osm(engine: Engine) -> None:
    LOG.info("Stage 1: OSM walking network")
    ox.settings.use_cache = True
    ox.settings.cache_folder = os.environ.get("OSMNX_CACHE", "./cache")
    ox.settings.log_console = False
    # footway=sidewalk separates sidewalks from real paths; surface is kept for later use.
    ox.settings.useful_tags_way = sorted(set(ox.settings.useful_tags_way) | {"footway", "surface"})

    # One query over the union of both cities. osmnx drops every edge that leaves
    # the requested boundary, so downloading the cities one by one and merging
    # would lose each street and trail that crosses the Kitchener-Waterloo line
    # and leave two networks with no connection between them.
    LOG.info("  downloading %s", " + ".join(PLACES))
    G = overpass_call("OSM walking network", lambda: ox.graph_from_place(
        PLACES, network_type="walk", simplify=True, custom_filter=WALK_PLUS_TRAILS_FILTER,
    ))
    G = ox.convert.to_undirected(G)
    LOG.info("  graph: %d nodes, %d edges", G.number_of_nodes(), G.number_of_edges())

    nodes, edges = ox.graph_to_gdfs(G, nodes=True, edges=True, fill_edge_geometry=True)

    nodes = nodes.reset_index()[["osmid", "geometry"]].rename(columns={"osmid": "node_id"})
    nodes["node_id"] = nodes["node_id"].astype("int64")

    edges = edges.reset_index()
    for tag in ("highway", "name", "footway", "surface"):
        if tag not in edges.columns:
            edges[tag] = None
        edges[tag] = edges[tag].map(flatten_tag)
    edges = edges[["u", "v", "key", "length", "highway", "name", "footway", "surface", "geometry"]].rename(
        columns={"u": "u_id", "v": "v_id", "key": "edge_key", "length": "length_m", "name": "osm_name"}
    )
    edges = edges[edges.geometry.geom_type == "LineString"]
    edges["u_id"] = edges["u_id"].astype("int64")
    edges["v_id"] = edges["v_id"].astype("int64")
    edges["edge_key"] = edges["edge_key"].astype("int32")
    edges["length_m"] = edges["length_m"].astype("float64")
    edges = edges.drop_duplicates(subset=["u_id", "v_id", "edge_key"])

    truncate(engine, "edges", "nodes")
    nodes.rename_geometry("geom").to_postgis("nodes", engine, if_exists="append", index=False, chunksize=10000)
    edges.rename_geometry("geom").to_postgis("edges", engine, if_exists="append", index=False, chunksize=10000)
    LOG.info("  wrote %d nodes and %d edges", len(nodes), len(edges))


# ---------------------------------------------------------------------------
# Stage 2: municipal layers
# ---------------------------------------------------------------------------


def lidar_hull(engine: Engine):
    """Convex hull (WGS84) of the measured LiDAR canopy, or None if not loaded."""
    with engine.connect() as conn:
        wkb = conn.execute(text(
            "SELECT ST_AsBinary(ST_Transform(ST_ConvexHull(ST_Collect(geom)), 4326)) "
            "FROM canopy WHERE source = 'kitchener_canopy_2019'"
        )).scalar()
    return shapely.from_wkb(bytes(wkb)) if wkb is not None else None


def outside_hull(gdf: gpd.GeoDataFrame, hull) -> gpd.GeoDataFrame:
    """Keep polygons whose (projected) centroid lies outside the LiDAR hull."""
    if hull is None or gdf.empty:
        return gdf
    centroids = gdf.geometry.to_crs(epsg=METRIC_SRID).centroid.to_crs(epsg=WGS84)
    return gdf[~centroids.within(hull)]


def load_polygon_layer(
    layer: ArcGISLayer, table: str, source: str, engine: Engine, weight: float = 1.0, proxy: bool = False
) -> None:
    """Load a polygon layer. `proxy` layers stand in for measured canopy and
    are dropped wherever LiDAR canopy exists."""
    hull = lidar_hull(engine) if proxy else None
    n = 0
    for gdf in layer.iter_frames():
        gdf = gdf[gdf.geometry.geom_type.isin(["Polygon", "MultiPolygon"])].copy()
        gdf = outside_hull(gdf, hull)
        if gdf.empty:
            continue
        gdf["geometry"] = gdf.geometry.make_valid()
        gdf["source"] = source
        gdf["weight"] = weight
        n += write_gdf(gdf, table, engine, ["source", "weight"])
        LOG.info("  %s: %d features so far", source, n)
    LOG.info("  %s -> %s: %d features%s", source, table, n, " (outside LiDAR only)" if proxy else "")


# Canopy proxies for where no LiDAR canopy exists (all of Waterloo; Kitchener's
# 2019 LiDAR layer covers 22.5 km2). `weight` is the canopy fraction applied
# inside the polygon. These are MEASURED, not assumed: each class's polygons
# that fall inside Kitchener's LiDAR footprint were intersected with the LiDAR
# canopy and the area-weighted covered fraction taken (Sept 2026 run; controls
# leisure=pitch 0.01, landuse=grass 0.14, landuse=residential 0.28):
#   natural=wood 0.79 (330 polys, 8.3 km2)   leisure=nature_reserve 0.67 (38, 5.4 km2)
#   natural=wetland 0.55 (45, 0.9 km2)        landuse=cemetery 0.42 (5, 0.3 km2)
#   natural=scrub 0.38 (22, 0.35 km2)         leisure=park 0.36 (223, 5.1 km2)
#   Region "Significant Woodlands" 0.62 (56, 7.1 km2)
# landuse=forest (1 poly, 0.75) and orchard (1 poly, 0.60) are too few to
# calibrate on their own and take the wood value. Proxies are only ever used
# outside the LiDAR footprint; where LiDAR exists it is the sole polygon source.
OSM_CANOPY_CLASSES = {
    # (tag, value): (source, weight)
    ("natural", "wood"): ("osm_wood", 0.79),
    ("landuse", "forest"): ("osm_wood", 0.79),
    ("landuse", "orchard"): ("osm_wood", 0.79),
    ("leisure", "nature_reserve"): ("osm_nature_reserve", 0.67),
    ("natural", "wetland"): ("osm_wetland", 0.55),
    ("landuse", "cemetery"): ("osm_cemetery", 0.42),
    ("natural", "scrub"): ("osm_scrub", 0.38),
    ("leisure", "park"): ("osm_park", 0.36),
}
REGION_WOODLANDS_WEIGHT = 0.62
OSM_TREE_ROW_BUFFER_M = 6
OSM_TREE_ROW_WEIGHT = 0.61  # measured: 24 buffered rows, 3.8 ha inside LiDAR


def load_osm_canopy(engine: Engine) -> None:
    ox.settings.use_cache = True
    ox.settings.cache_folder = os.environ.get("OSMNX_CACHE", "./cache")
    ox.settings.log_console = False
    tags: dict[str, list[str]] = {}
    for key, value in OSM_CANOPY_CLASSES:
        tags.setdefault(key, []).append(value)
    tags["natural"].append("tree_row")

    frames = []
    for place in PLACES:
        LOG.info("  downloading OSM land cover for %s", place)
        try:
            frames.append(overpass_call(
                f"OSM land cover for {place}", lambda p=place: ox.features_from_place(p, tags=tags)
            ))
        except Exception as exc:  # one city failing should not sink the other
            LOG.error("  OSM land cover for %s failed: %s", place, exc)
    if not frames:
        return
    gdf = pd.concat(frames)
    # A feature straddling the city line comes back for both cities.
    gdf = gdf[~gdf.index.duplicated()].reset_index(drop=True)
    gdf = gpd.GeoDataFrame(gdf, geometry="geometry", crs=WGS84)

    # Proxies only stand in where nothing was measured.
    hull = lidar_hull(engine)

    out = []
    for (key, value), (source, weight) in OSM_CANOPY_CLASSES.items():
        if key not in gdf.columns:
            continue
        sub = gdf[(gdf[key] == value) & gdf.geometry.geom_type.isin(["Polygon", "MultiPolygon"])].copy()
        sub = outside_hull(sub, hull)
        if sub.empty:
            continue
        sub["source"], sub["weight"] = source, weight
        out.append(sub[["source", "weight", "geometry"]])
        LOG.info("  %s=%s -> %s: %d polygons (weight %.2f, outside LiDAR only)", key, value, source, len(sub), weight)
    if "natural" in gdf.columns:
        rows = gdf[(gdf["natural"] == "tree_row") & gdf.geometry.geom_type.isin(["LineString", "MultiLineString"])].copy()
        if not rows.empty:
            rows = rows.to_crs(epsg=METRIC_SRID)
            rows["geometry"] = rows.geometry.buffer(OSM_TREE_ROW_BUFFER_M)
            rows = outside_hull(rows.to_crs(epsg=WGS84), hull)
        if not rows.empty:
            rows["source"], rows["weight"] = "osm_tree_row", OSM_TREE_ROW_WEIGHT
            out.append(rows[["source", "weight", "geometry"]])
            LOG.info("  natural=tree_row -> osm_tree_row: %d rows buffered %d m (weight %.2f)",
                     len(rows), OSM_TREE_ROW_BUFFER_M, OSM_TREE_ROW_WEIGHT)
    if not out:
        return
    allp = pd.concat(out)
    # One polygon tagged both natural=wood and landuse=forest is one osm_wood.
    allp = allp[~allp.assign(_id=allp.index).duplicated(["_id", "source"])]
    allp = gpd.GeoDataFrame(allp.reset_index(drop=True), geometry="geometry", crs=WGS84)
    allp["geometry"] = allp.geometry.make_valid()
    n = write_gdf(allp, "canopy", engine, ["source", "weight"])
    LOG.info("  osm land cover -> canopy: %d polygons", n)


# Inventory status values that mean a tree is actually standing. Kitchener:
# ACTIVE 76,670 / REMOVED 17,973 / PLANNED+POTENTIAL PLANTING 4,775. Waterloo:
# Existing 47,186 / Stumped 11,764 / Proposed 1,331 / To Be Stumped 649 /
# To Be Removed 366 (still standing) / Peg, Stump. (Sept 2026 counts.)
STANDING_TREE_STATUS = {"ACTIVE", "EXISTING", "TO BE REMOVED"}
# Crown radius from trunk diameter, MEASURED on Kitchener's 2019 LiDAR canopy
# around 7,206 ACTIVE inventory trees with a DBH: canopy coverage in 1 m rings
# out from each trunk, per DBH class; the crown edge is where coverage falls
# midway between the core (~0.97) and the neighbourhood background.
#   DBH cm : <10   10-20  20-30  30-45  45-60  60-90  90+
#   edge m :  1.0   2.4    4.1    5.0    6.4    7.4    8.6
# radius_m = CROWN_A + CROWN_B * sqrt(dbh_cm) fits these with RMSE 0.22 m
# (linear 0.63 m, log 0.50 m). Trees without a DBH take the crown of the
# inventory median tree (Kitchener median DBH ~20 cm -> 3.3 m).
CROWN_A = -1.16
CROWN_B = 0.997
CROWN_MIN_M = 0.5
CROWN_MAX_M = 9.0
CROWN_DEFAULT_M = 3.3


def crown_radius(dbh_cm: pd.Series) -> pd.Series:
    r = CROWN_A + CROWN_B * np.sqrt(dbh_cm.astype("float64"))
    return r.clip(lower=CROWN_MIN_M, upper=CROWN_MAX_M).fillna(CROWN_DEFAULT_M)


def load_tree_points(layer: ArcGISLayer, source: str, engine: Engine) -> None:
    """Standing inventory trees with measured DBH and a derived crown radius."""
    n = dropped = 0
    for gdf in layer.iter_frames():
        gdf = gdf[gdf.geometry.geom_type == "Point"].copy()
        if gdf.empty:
            continue
        status_col = pick_column(gdf, "STATUS")
        gdf["status"] = gdf[status_col].astype("string") if status_col else None
        if status_col:
            keep = gdf["status"].fillna("").str.strip().str.upper().isin(STANDING_TREE_STATUS)
            dropped += int((~keep).sum())
            gdf = gdf[keep].copy()
        if gdf.empty:
            continue
        type_col = pick_column(gdf, "TREE_TYPE", "LOCATION")
        gdf["tree_type"] = gdf[type_col].astype("string") if type_col else None
        dbh = numeric_or_none(gdf, pick_column(gdf, "DBH"))
        dbh = dbh.where((dbh > 0) & (dbh < 300))  # cm; larger values are data-entry errors (max seen 5556)
        gdf["dbh_cm"] = dbh
        gdf["crown_m"] = crown_radius(dbh)
        gdf["source"] = source
        n += write_gdf(gdf, "tree_points", engine, ["source", "status", "tree_type", "dbh_cm", "crown_m"])
    LOG.info("  %s -> tree_points: %d standing trees (%d removed/planned/stumped dropped)", source, n, dropped)


def load_water(layer: ArcGISLayer, source: str, engine: Engine) -> None:
    """Polygons go to `waterbodies`, lines to `creeks`."""
    n_poly = n_line = 0
    for gdf in layer.iter_frames():
        if gdf.empty:
            continue
        name_col = pick_column(gdf, "NAME", "WATERCOURSE")
        gdf["name"] = gdf[name_col].astype("string") if name_col else None
        gdf["source"] = source
        gdf["geometry"] = gdf.geometry.make_valid()
        polys = gdf[gdf.geometry.geom_type.isin(["Polygon", "MultiPolygon"])]
        lines = gdf[gdf.geometry.geom_type.isin(["LineString", "MultiLineString"])]
        n_poly += write_gdf(polys, "waterbodies", engine, ["source", "name"])
        n_line += write_gdf(lines, "creeks", engine, ["source", "name"])
    LOG.info("  %s -> waterbodies: %d, creeks: %d", source, n_poly, n_line)


def load_trails(layer: ArcGISLayer, source: str, engine: Engine, priority: bool) -> None:
    """Load trail centrelines.

    Drops sidewalks and proposed/removed segments, reads surface, winter
    maintenance (WINTER_* or CLEARED_BY) and any HIGH_PRIORITY_NETWORK flag.
    """
    n = dropped = 0
    for gdf in layer.iter_frames():
        gdf = gdf[gdf.geometry.geom_type.isin(["LineString", "MultiLineString"])].copy()
        if gdf.empty:
            continue

        before = len(gdf)
        keep = pd.Series(True, index=gdf.index)
        for col in gdf.columns:
            up = str(col).upper()
            if up in {"PATH_TYPE", "FEATURE_TYPE", "CATEGORY", "SUBCATEGORY", "TRAILTYPE", "TYPE"}:
                keep &= ~contains_any(gdf[col], "SIDEWALK")
            if up in {"STATUS", "LIFECYCLESTATUS"}:
                keep &= ~contains_any(gdf[col], "PROPOSED", "REMOVED", "ABANDONED", "CLOSED", "RETIRED")
        gdf = gdf[keep]
        dropped += before - len(gdf)
        if gdf.empty:
            continue

        name_col = pick_column(gdf, "TRAIL_NAME", "TRAILNAME", "ROUTE_NAME", "NAME")
        surface_col = pick_column(gdf, "SURFACE", "MATERIAL")
        winter_col = pick_column(gdf, "WINTER", "CLEARED")
        priority_col = pick_column(gdf, "PRIORITY")

        gdf["name"] = gdf[name_col].astype("string") if name_col else None
        gdf["surface"] = gdf[surface_col].astype("string") if surface_col else None
        gdf["winter_maintained"] = to_bool_series(gdf[winter_col]) if winter_col else None
        # eq(True): None -> False without pandas' deprecated object-dtype fillna downcast.
        flagged = to_bool_series(gdf[priority_col]).eq(True) if priority_col else False
        gdf["priority"] = priority | flagged
        gdf["source"] = source
        n += write_gdf(gdf, "trails", engine, ["source", "name", "surface", "winter_maintained", "priority"])
    LOG.info("  %s -> trails: %d segments kept, %d dropped (priority layer=%s)", source, n, dropped, priority)


def numeric_or_none(df: pd.DataFrame, col: str | None) -> pd.Series:
    if col is None:
        return pd.Series([None] * len(df), index=df.index, dtype="object")
    return pd.to_numeric(df[col], errors="coerce")


def load_counter_locations(layer: ArcGISLayer, engine: Engine) -> None:
    """EcoCounter sensor points (the spatial half of the LOC_ID join)."""
    cols = ["loc_id", "name", "status", "counter_type", "wkdy_ped", "wknd_ped", "wkdy_bike", "wknd_bike"]
    n = 0
    for gdf in layer.iter_frames():
        gdf = gdf[gdf.geometry.geom_type == "Point"].copy()
        if gdf.empty:
            continue
        id_col = "ID" if "ID" in gdf.columns else pick_column(gdf, "LOC_ID", "ID")
        if id_col is None:
            LOG.warning("  counter locations: no ID column, skipping")
            return
        name_col = pick_column(gdf, "LOCATION", "NAME", "DESC")
        gdf["loc_id"] = norm_id_series(gdf[id_col])
        gdf["name"] = gdf[name_col].astype("string") if name_col else None
        gdf["status"] = gdf["STATUS"].astype("string") if "STATUS" in gdf else None
        gdf["counter_type"] = gdf["TYPE"].astype("string") if "TYPE" in gdf else None
        for out_col, needle in (("wkdy_ped", "WKDY_PED"), ("wknd_ped", "WKND_PED"),
                                ("wkdy_bike", "WKDY_BIKE"), ("wknd_bike", "WKND_BIKE")):
            gdf[out_col] = numeric_or_none(gdf, pick_column(gdf, needle))
        gdf = gdf[gdf["loc_id"].notna()]
        n += write_gdf(gdf, "counter_locations", engine, cols)
    LOG.info("  counter_locations: %d sites", n)


def load_counter_counts(layer: ArcGISLayer, engine: Engine) -> None:
    """Hourly EcoCounter rows (the tabular half of the LOC_ID join).

    The DATE field is epoch-milliseconds whose clock reads *local* Waterloo
    time (pedestrian peaks land at 16:00-19:00 and the trough at 03:00 when the
    value is decoded as UTC), so it is kept naive and treated as local.
    """
    frames = [df for df in layer.iter_frames() if not df.empty]
    if not frames:
        LOG.warning("  counter counts: empty table")
        return
    df = pd.concat(frames, ignore_index=True)

    loc_col = "LOC_ID" if "LOC_ID" in df.columns else pick_column(df, "LOC_ID", "LOCATION", "SITE", "ID")
    date_col = pick_column(df, "DATE", "TIME")
    if loc_col is None or date_col is None:
        LOG.warning("  counter counts: could not identify LOC_ID/DATE columns (%s)", list(df.columns))
        return
    ped_col = pick_column(df, "PEDESTRIAN_TOTAL", "PED_TOTAL", "PEDESTRIAN")
    bike_col = pick_column(df, "CYCLIST_TOTAL", "BIKE_TOTAL", "CYCLIST", "BIKE")
    total_col = pick_column(df, "TOTAL_COUNT", "TOTAL")

    raw = df[date_col]
    ts = (pd.to_datetime(raw, unit="ms", errors="coerce") if pd.api.types.is_numeric_dtype(raw)
          else pd.to_datetime(raw, errors="coerce"))
    out = pd.DataFrame({
        "loc_id": norm_id_series(df[loc_col]),
        "count_ts": ts,
        "count_date": ts.dt.date,
        "ped_count": numeric_or_none(df, ped_col),
        "bike_count": numeric_or_none(df, bike_col),
        "total_count": numeric_or_none(df, total_col),
    })
    if total_col is None:
        out["total_count"] = out[["ped_count", "bike_count"]].sum(axis=1, min_count=1)
    out = out.dropna(subset=["loc_id", "count_ts"])
    out.to_sql("counter_counts", engine, if_exists="append", index=False, chunksize=10000)
    LOG.info("  counter_counts: %d hourly rows (ped=%s, bike=%s, total=%s)", len(out), ped_col, bike_col, total_col)


# StreetLight exports name things slightly differently between products; each
# entry lists the candidate substrings tried in order (case-insensitive).
STREETLIGHT_COLUMNS = {
    "segment_id": ("ZONE ID", "SEGMENT ID", "SEGMENT_ID", "ZONE_ID", "OSM ID", "ID"),
    "name": ("ZONE NAME", "SEGMENT NAME", "ROAD NAME", "NAME"),
    "mode": ("MODE OF TRAVEL", "MODE"),
    "day_type": ("DAY TYPE", "DAY_TYPE", "DAYTYPE"),
    "day_part": ("DAY PART", "DAY_PART", "DAYPART"),
    "volume": ("AVERAGE DAILY SEGMENT TRAFFIC", "AVERAGE DAILY ZONE TRAFFIC", "STL VOLUME",
               "STL INDEX", "AVG DAILY", "VOLUME", "INDEX"),
}

STREETLIGHT_MODES = {"PED": "pedestrian", "WALK": "pedestrian", "BIC": "bicycle", "BIKE": "bicycle",
                     "CYCL": "bicycle", "VEH": "vehicle", "ALL VEH": "vehicle", "TRUCK": "vehicle"}


def normalise_day_type(v: object) -> str:
    """'1: Weekday (M-Th)' -> 'weekday'; '0: All Days (M-Su)' -> 'all'."""
    s = str(v or "").upper()
    if "WEEKEND" in s or "SA-SU" in s:
        return "weekend"
    if "WEEKDAY" in s or "M-TH" in s or "M-F" in s:
        return "weekday"
    return "all"


def normalise_day_part(v: object) -> str:
    """'2: Peak AM (6am-10am)' -> 'peak_am'; '0: All Day (12am-12am)' -> 'all_day'."""
    s = str(v or "").upper()
    for needle, key in (("EARLY", "early_am"), ("PEAK AM", "peak_am"), ("AM PEAK", "peak_am"),
                        ("MID", "mid_day"), ("PEAK PM", "peak_pm"), ("PM PEAK", "peak_pm"),
                        ("LATE", "late_pm"), ("EVENING", "late_pm")):
        if needle in s:
            return key
    return "all_day"


def normalise_mode(v: object) -> str | None:
    s = str(v or "").upper()
    for needle, key in STREETLIGHT_MODES.items():
        if needle in s:
            return key
    return None


def read_streetlight_file(path: Path) -> gpd.GeoDataFrame | None:
    """Read one StreetLight export. Spatial formats are read directly; CSVs need a
    WKT column or a sibling zone/segment file with the same stem."""
    suffix = path.suffix.lower()
    if suffix in {".shp", ".geojson", ".json", ".gpkg"}:
        return gpd.read_file(path)
    if suffix != ".csv":
        return None
    df = pd.read_csv(path, low_memory=False)
    wkt_col = pick_column(df, "WKT", "GEOMETRY", "GEOM")
    if wkt_col is not None:
        return gpd.GeoDataFrame(df, geometry=gpd.GeoSeries.from_wkt(df[wkt_col]), crs=WGS84)
    for sib in path.parent.glob(f"{path.stem}*"):
        if sib.suffix.lower() in {".shp", ".geojson", ".gpkg"}:
            zones = gpd.read_file(sib)
            key_z = pick_column(zones, *STREETLIGHT_COLUMNS["segment_id"])
            key_d = pick_column(df, *STREETLIGHT_COLUMNS["segment_id"])
            if key_z and key_d:
                zones = zones[[key_z, zones.geometry.name]].rename(columns={key_z: key_d})
                zones[key_d] = norm_id_series(zones[key_d])
                df[key_d] = norm_id_series(df[key_d])
                return gpd.GeoDataFrame(df.merge(zones, on=key_d, how="inner"), geometry=zones.geometry.name, crs=zones.crs)
    LOG.warning("  streetlight: %s has no geometry (no WKT column or sibling zone file)", path.name)
    return None


def load_streetlight(engine: Engine) -> None:
    """Stage the StreetLight pedestrian/bicycle/vehicle segment volumes, if provided.

    Looks for exports under STREETLIGHT_DIR (shapefile, GeoJSON, GeoPackage, or
    CSV + zone geometry). Nothing found is normal until the UW Geospatial Centre
    request has been fulfilled; the weights stage then relies on EcoCounters.
    """
    root = Path(STREETLIGHT_DIR)
    files = sorted(p for p in root.rglob("*") if p.suffix.lower() in {".shp", ".geojson", ".json", ".gpkg", ".csv"})
    if not files:
        LOG.info("  streetlight: no exports in %s, skipping (EcoCounters only)", root)
        return
    truncate(engine, "streetlight_segments")
    n = 0
    for path in files:
        gdf = read_streetlight_file(path)
        if gdf is None or gdf.empty:
            continue
        if gdf.crs is None:
            gdf = gdf.set_crs(epsg=WGS84)
        cols = {k: pick_column(gdf, *needles) for k, needles in STREETLIGHT_COLUMNS.items()}
        if cols["volume"] is None:
            LOG.warning("  streetlight: %s has no volume column (%s), skipping", path.name, list(gdf.columns)[:12])
            continue
        gdf["segment_id"] = norm_id_series(gdf[cols["segment_id"]]) if cols["segment_id"] else None
        gdf["name"] = gdf[cols["name"]].astype("string") if cols["name"] else None
        gdf["mode"] = gdf[cols["mode"]].map(normalise_mode) if cols["mode"] else "pedestrian"
        gdf["day_type"] = gdf[cols["day_type"]].map(normalise_day_type) if cols["day_type"] else "all"
        gdf["day_part"] = gdf[cols["day_part"]].map(normalise_day_part) if cols["day_part"] else "all_day"
        gdf["volume"] = pd.to_numeric(gdf[cols["volume"]], errors="coerce") * STREETLIGHT_VOLUME_SCALE
        gdf["source_file"] = path.name
        gdf = gdf[gdf["mode"].notna() & gdf["volume"].notna() & gdf.geometry.notna()]
        n += write_gdf(gdf, "streetlight_segments", engine,
                       ["segment_id", "name", "mode", "day_type", "day_part", "volume", "source_file"])
        LOG.info("  streetlight: %s -> %d rows (volume column: %s)", path.name, len(gdf), cols["volume"])
    LOG.info("  streetlight_segments: %d rows", n)


def env_list(name: str) -> set[str] | None:
    raw = os.environ.get(name, "").strip()
    return {t.strip() for t in raw.split(",") if t.strip()} or None


def load_layers(engine: Engine) -> None:
    LOG.info("Stage 2: municipal layers")
    session = requests.Session()
    session.headers["User-Agent"] = "kw-microclimate-navigator-etl/1.0"

    def layer(key: str) -> ArcGISLayer:
        lyr = ArcGISLayer(SOURCES[key], session)
        LOG.info("  %s -> %s (page %d, pagination=%s)", key, lyr.name, lyr.page_size, lyr.supports_pagination)
        return lyr

    # (step key, target tables, source LIKE pattern, loader). A full run
    # truncates the target tables; a run narrowed with ETL_LAYERS deletes only
    # the rows whose `source` matches, so sibling sources in shared tables
    # (e.g. LiDAR canopy vs OSM land cover) survive.
    steps = [
        ("canopy_kitchener", ["canopy"], "kitchener_canopy_2019", lambda: load_polygon_layer(layer("canopy_kitchener"), "canopy", "kitchener_canopy_2019", engine)),
        ("woodlands_region", ["canopy"], "region_woodlands", lambda: load_polygon_layer(
            layer("woodlands_region"), "canopy", "region_woodlands", engine,
            weight=REGION_WOODLANDS_WEIGHT, proxy=True)),
        ("canopy_osm", ["canopy"], "osm_%", lambda: load_osm_canopy(engine)),
        ("trees_kitchener", ["tree_points"], "kitchener_tree_inventory", lambda: load_tree_points(layer("trees_kitchener"), "kitchener_tree_inventory", engine)),
        ("trees_waterloo", ["tree_points"], "waterloo_street_trees", lambda: load_tree_points(layer("trees_waterloo"), "waterloo_street_trees", engine)),
        ("water_waterloo", ["waterbodies", "creeks"], "waterloo_water_bodies", lambda: load_water(layer("water_waterloo"), "waterloo_water_bodies", engine)),
        ("water_kitchener", ["waterbodies", "creeks"], "kitchener_surface_water", lambda: load_water(layer("water_kitchener"), "kitchener_surface_water", engine)),
        ("creeks_region", ["waterbodies", "creeks"], "region_creeks", lambda: load_water(layer("creeks_region"), "region_creeks", engine)),
        ("trails_waterloo_pathways", ["trails"], "waterloo_pathways", lambda: load_trails(layer("trails_waterloo_pathways"), "waterloo_pathways", engine, False)),
        ("trails_waterloo_major", ["trails"], "waterloo_major_routes", lambda: load_trails(layer("trails_waterloo_major"), "waterloo_major_routes", engine, True)),
        ("trails_kitchener", ["trails"], "kitchener_trails", lambda: load_trails(layer("trails_kitchener"), "kitchener_trails", engine, False)),
        ("trails_region", ["trails"], "region_trails", lambda: load_trails(layer("trails_region"), "region_trails", engine, False)),
        ("counter_locations", ["counter_locations"], None, lambda: load_counter_locations(layer("counter_locations"), engine)),
        ("counter_counts", ["counter_counts"], None, lambda: load_counter_counts(layer("counter_counts"), engine)),
        # load_streetlight truncates its own table only when files are present
        ("streetlight", [], None, lambda: load_streetlight(engine)),
    ]
    only = env_list("ETL_LAYERS")
    if only:
        unknown = only - {k for k, *_ in steps}
        if unknown:
            LOG.warning("  ETL_LAYERS names unknown steps: %s", ", ".join(sorted(unknown)))
        steps = [s for s in steps if s[0] in only]
        with engine.begin() as conn:
            for _key, tables, pattern, _fn in steps:
                for table in tables:
                    if pattern is None:
                        conn.execute(text(f"TRUNCATE {table} RESTART IDENTITY CASCADE"))
                    else:
                        conn.execute(text(f"DELETE FROM {table} WHERE source LIKE :p"), {"p": pattern})
    else:
        tables = {t for _, ts, _, _ in steps for t in ts}
        if tables:
            truncate(engine, *sorted(tables))

    failures = []
    for key, _tables, _pattern, fn in steps:
        t0 = time.perf_counter()
        try:
            fn()
            LOG.info("  %s done in %.0fs", key, time.perf_counter() - t0)
        except Exception as exc:  # keep going; a missing layer should not sink the run
            LOG.error("  %s FAILED: %s", key, exc)
            failures.append(key)
    if failures:
        LOG.warning("  layers that failed: %s", ", ".join(failures))


# ---------------------------------------------------------------------------
# Stage 3: edge weights in PostGIS
# ---------------------------------------------------------------------------


WEIGHT_STAGES = ("canopy", "water", "trails", "crowd", "sentinel")


def compute_weights(engine: Engine) -> None:
    stages = env_list("ETL_WEIGHT_STAGES") or set(WEIGHT_STAGES)
    unknown = stages - set(WEIGHT_STAGES)
    if unknown:
        LOG.warning("  ETL_WEIGHT_STAGES names unknown stages: %s", ", ".join(sorted(unknown)))
    LOG.info("Stage 3: edge weights (%s)", ", ".join(s for s in WEIGHT_STAGES if s in stages))

    def step(label: str, stage: str, sql: str) -> None:
        if stage in stages:
            run_sql(engine, label, sql)

    run_sql(engine, "metric copy of edges", f"""
        DROP TABLE IF EXISTS edges_utm;
        CREATE TABLE edges_utm AS
            SELECT id,
                   ST_Transform(geom, {METRIC_SRID}) AS geom,
                   ST_Length(ST_Transform(geom, {METRIC_SRID})) AS len,
                   ST_Buffer(ST_Transform(geom, {METRIC_SRID}), {CANOPY_CORRIDOR_M}, 'endcap=flat') AS corridor
            FROM edges;
        CREATE INDEX edges_utm_geom_idx ON edges_utm USING GIST (geom);
        CREATE INDEX edges_utm_corridor_idx ON edges_utm USING GIST (corridor);
        ANALYZE edges_utm;
    """)

    # init.sql only runs on a fresh volume; databases made before this column existed need it.
    run_sql(engine, "ensure base_canopy_pct",
            "ALTER TABLE edges ADD COLUMN IF NOT EXISTS base_canopy_pct DOUBLE PRECISION;")

    step("reset canopy", "canopy", "UPDATE edges SET canopy_pct = 0;")
    step("reset water", "water", "UPDATE edges SET water_proximity_m = NULL;")
    step("reset trails", "trails",
         "UPDATE edges SET is_trail = FALSE, trail_overlap = 0, trail_priority = FALSE, winter_maintained = NULL;")
    step("reset crowd", "crowd",
         "UPDATE edges SET pedestrian_volume = NULL, crowd_source = NULL, crowd_index = 0;")

    # -- canopy: polygon coverage -------------------------------------------
    step("subdivide canopy", "canopy", """
        DROP TABLE IF EXISTS canopy_parts;
        CREATE TABLE canopy_parts AS
            SELECT source, weight,
                   ST_Subdivide(ST_CollectionExtract(ST_MakeValid(geom), 3), 256) AS geom
            FROM canopy
            WHERE NOT ST_IsEmpty(geom);
        CREATE INDEX canopy_parts_geom_idx ON canopy_parts USING GIST (geom);
        ANALYZE canopy_parts;
    """)
    # Canopy is measured over the edge CORRIDOR (centreline +- CANOPY_CORRIDOR_M),
    # not the centreline itself: a runner is on the sidewalk / path edge, and on
    # Kitchener streets LiDAR canopy over the centreline is 6 % while the
    # corridor is 13-17 %. Covered area fraction per source (LiDAR, Regional
    # woodlands, OSM classes), each scaled by that source's measured canopy
    # density; the edge takes the best-supported source rather than a sum, so
    # overlapping sources do not double count. Within a source the covered area
    # is capped at the corridor's own, because OSM polygons overlap each other
    # (a wood mapped inside a forest).
    step("canopy_pct (polygons)", "canopy", """
        UPDATE edges e
           SET canopy_pct = LEAST(1.0, s.frac)
          FROM (
              SELECT id, MAX(frac) AS frac
                FROM (
                    SELECT eu.id,
                           c.weight * LEAST(SUM(ST_Area(ST_Intersection(eu.corridor, c.geom))),
                                            ST_Area(eu.corridor))
                             / NULLIF(ST_Area(eu.corridor), 0) AS frac
                      FROM edges_utm eu
                      JOIN canopy_parts c ON ST_Intersects(eu.corridor, c.geom)
                     GROUP BY eu.id, eu.corridor, c.source, c.weight
                ) per_source
               GROUP BY id
          ) s
         WHERE s.id = e.id AND s.frac IS NOT NULL;
    """)

    # -- canopy: inventory trees, each with its own measured crown -----------
    # Fraction of the corridor under the union of crown discs. Inside the
    # LiDAR footprint this is redundant (LiDAR already saw the trees) and the
    # MAX keeps whichever is larger; elsewhere it is the only street-level
    # shade source.
    step("canopy_pct (tree points)", "canopy", f"""
        UPDATE edges e
           SET canopy_pct = LEAST(1.0, GREATEST(e.canopy_pct, s.frac))
          FROM (
              SELECT eu.id,
                     ST_Area(ST_Intersection(eu.corridor, ST_Union(ST_Buffer(t.geom, t.crown_m))))
                       / NULLIF(ST_Area(eu.corridor), 0) AS frac
                FROM edges_utm eu
                JOIN tree_points t ON ST_DWithin(eu.corridor, t.geom, {CROWN_MAX_M})
               GROUP BY eu.id, eu.corridor
          ) s
         WHERE s.id = e.id AND s.frac IS NOT NULL;
    """)

    step("base_canopy_pct", "canopy", "UPDATE edges SET base_canopy_pct = canopy_pct;")

    # -- canopy: Sentinel-2 L2A NDVI (leaf-on), fitted to Kitchener LiDAR ----
    # Downloads a low-cloud T17TNJ scene on first run (Earth Search COGs).
    # Inside the LiDAR hull the 2019 polygons stay authoritative; elsewhere
    # sat_canopy_pct is max'd into canopy_pct so Waterloo streets get a
    # measured vegetation signal instead of tree-inventory-only shade.
    if stages & {"canopy", "sentinel"}:
        try:
            import fetch_sentinel as sat
        except ImportError:
            import importlib.util
            spec = importlib.util.spec_from_file_location(
                "fetch_sentinel", Path(__file__).resolve().parent / "fetch_sentinel.py"
            )
            sat = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(sat)
        t0 = time.perf_counter()
        if "sentinel" in stages:
            # The scene is optional: without it the water, trail and crowd
            # stages below must still run.
            try:
                tif = sat.ensure_scene(sat.sentinel_dir())
            except Exception as exc:
                LOG.error("  sentinel scene unavailable, satellite canopy not updated: %s", exc)
            else:
                # Back to the pre-satellite canopy, or a rerun could only ever raise it.
                run_sql(engine, "reset sentinel", """
                    UPDATE edges
                       SET sat_ndvi = NULL, sat_canopy_pct = NULL, sat_scene_date = NULL,
                           canopy_pct = COALESCE(base_canopy_pct, canopy_pct);
                """)
                sat.sample_edges(engine, tif)
        # Also after a canopy-only run, which has just overwritten canopy_pct.
        sat.merge_canopy(engine)
        LOG.info("  %-32s %6.1fs", "sentinel NDVI -> edges", time.perf_counter() - t0)

    # -- water proximity -----------------------------------------------------
    step("water_proximity_m", "water", f"""
        UPDATE edges e
           SET water_proximity_m = s.d
          FROM (
              SELECT eu.id, MIN(x.d) AS d
                FROM edges_utm eu
                CROSS JOIN LATERAL (
                    SELECT ST_Distance(eu.geom, w.geom) AS d
                      FROM waterbodies w
                     WHERE ST_DWithin(eu.geom, w.geom, {WATER_SEARCH_M})
                    UNION ALL
                    SELECT ST_Distance(eu.geom, c.geom)
                      FROM creeks c
                     WHERE ST_DWithin(eu.geom, c.geom, {WATER_SEARCH_M})
                ) x
               GROUP BY eu.id
          ) s
         WHERE s.id = e.id;
    """)

    # -- trails ---------------------------------------------------------------
    step("trail overlap fractions", "trails", f"""
        DROP TABLE IF EXISTS edge_trail_frac;
        CREATE TABLE edge_trail_frac AS
            SELECT eu.id,
                   ST_Length(ST_Intersection(eu.geom, ST_Buffer(ST_Collect(t.geom), {TRAIL_MATCH_M})))
                     / NULLIF(eu.len, 0) AS trail_frac,
                   ST_Length(ST_Intersection(eu.geom, ST_Buffer(ST_Collect(t.geom), {TRAIL_MATCH_WIDE_M})))
                     / NULLIF(eu.len, 0) AS trail_frac_wide,
                   COALESCE(
                     ST_Length(ST_Intersection(
                        eu.geom,
                        ST_Buffer(ST_Collect(t.geom) FILTER (WHERE t.priority), {TRAIL_MATCH_M})
                     )) / NULLIF(eu.len, 0), 0) AS priority_frac,
                   COALESCE(
                     ST_Length(ST_Intersection(
                        eu.geom,
                        ST_Buffer(ST_Collect(t.geom) FILTER (WHERE t.priority), {TRAIL_MATCH_WIDE_M})
                     )) / NULLIF(eu.len, 0), 0) AS priority_frac_wide
              FROM edges_utm eu
              JOIN trails t ON ST_DWithin(eu.geom, t.geom, {TRAIL_MATCH_WIDE_M})
             GROUP BY eu.id, eu.geom, eu.len;
    """)
    # A street or sidewalk running beside a trail used to inherit the whole
    # edge as "trail" once half of it fell inside a 12 m buffer (~213 km of
    # roads). Only path-type ways count, and the stored value is the fraction
    # of the edge inside the buffer, not 0/1.
    step("is_trail / trail_priority", "trails", f"""
        UPDATE edges e
           SET trail_overlap = CASE
                   WHEN COALESCE(e.highway, '') ~ '{PATH_HIGHWAYS}'
                    AND COALESCE(e.footway, '') NOT LIKE '%sidewalk%'
                   THEN LEAST(1.0, GREATEST(0.0, COALESCE(f.trail_frac_wide, 0)))
                   ELSE 0
               END,
               is_trail = COALESCE(e.highway, '') ~ '{PATH_HIGHWAYS}'
                          AND COALESCE(e.footway, '') NOT LIKE '%sidewalk%'
                          AND COALESCE(f.trail_frac_wide, 0) >= {TRAIL_MIN_FRACTION},
               trail_priority = COALESCE(e.highway, '') ~ '{PATH_HIGHWAYS}'
                          AND COALESCE(e.footway, '') NOT LIKE '%sidewalk%'
                          AND COALESCE(f.priority_frac_wide, 0) >= {TRAIL_MIN_FRACTION}
          FROM edge_trail_frac f
         WHERE f.id = e.id;
    """)
    step("winter_maintained", "trails", f"""
        UPDATE edges e
           SET winter_maintained = s.wm
          FROM (
              SELECT DISTINCT ON (eu.id) eu.id, t.winter_maintained AS wm
                FROM edges_utm eu
                JOIN trails t
                  ON t.source = 'waterloo_pathways'
                 AND t.winter_maintained IS NOT NULL
                 AND ST_DWithin(eu.geom, t.geom, {TRAIL_MATCH_M})
               ORDER BY eu.id, ST_Distance(eu.geom, t.geom)
          ) s
         WHERE s.id = e.id AND e.is_trail;
    """)

    # -- crowds: EcoCounter time-slice profiles --------------------------------
    # Average *daily* pedestrians per sensor. Days with a zero total or missing
    # hours are sensor outages, not quiet days, and are excluded. Slices follow
    # the StreetLight vocabulary so both sources answer the same question.
    step("counter_profiles", "crowd", f"""
        TRUNCATE counter_profiles;
        INSERT INTO counter_profiles (loc_id, day_type, day_part, avg_daily_ped, avg_daily_bike, sample_days)
        WITH hourly AS (
            SELECT loc_id,
                   count_ts::date                  AS d,
                   EXTRACT(ISODOW FROM count_ts)   AS dow,
                   EXTRACT(HOUR FROM count_ts)     AS hr,
                   COALESCE(ped_count, 0)          AS ped,
                   COALESCE(bike_count, 0)         AS bike
              FROM counter_counts
             WHERE count_ts IS NOT NULL
        ),
        valid_days AS (
            SELECT loc_id, d
              FROM hourly
             GROUP BY loc_id, d
            HAVING COUNT(*) >= {COUNTER_MIN_HOURS_PER_DAY} AND SUM(ped) + SUM(bike) > 0
        ),
        sliced AS (
            SELECT h.loc_id, h.d, dt.day_type, dp.day_part, h.ped, h.bike
              FROM hourly h
              JOIN valid_days v USING (loc_id, d)
              CROSS JOIN LATERAL (VALUES ('all'), (CASE WHEN h.dow <= 5 THEN 'weekday' ELSE 'weekend' END)) dt(day_type)
              CROSS JOIN LATERAL (VALUES ('all_day'),
                                         (CASE WHEN h.hr < 6  THEN 'early_am'
                                               WHEN h.hr < 10 THEN 'peak_am'
                                               WHEN h.hr < 15 THEN 'mid_day'
                                               WHEN h.hr < 19 THEN 'peak_pm'
                                               ELSE 'late_pm' END)) dp(day_part)
        ),
        daily AS (
            SELECT loc_id, day_type, day_part, d, SUM(ped) AS ped, SUM(bike) AS bike
              FROM sliced
             GROUP BY loc_id, day_type, day_part, d
        )
        SELECT loc_id, day_type, day_part, AVG(ped), AVG(bike), COUNT(*)
          FROM daily
         GROUP BY loc_id, day_type, day_part;
    """)

    # -- crowds: nearest EcoCounter -> pedestrian_volume -------------------------
    # Nearest sensor (ST_DWithin + KNN) within the corridor reach; the count is
    # scaled by a plateau + linear-decay kernel so an edge right at the sensor
    # takes the full daily count and one at the edge of reach takes none.
    step("pedestrian_volume (ecocounter)", "crowd", f"""
        WITH sites AS (
            SELECT l.geom, p.avg_daily_ped
              FROM counter_locations l
              JOIN counter_profiles p
                ON p.loc_id = l.loc_id AND p.day_type = 'all' AND p.day_part = 'all_day'
             WHERE p.sample_days >= {COUNTER_MIN_SAMPLE_DAYS}
               AND p.avg_daily_ped IS NOT NULL
               AND COALESCE(l.counter_type, '') NOT ILIKE '%cycl%'
        ),
        nearest AS (
            SELECT eu.id,
                   e.is_trail,
                   s.avg_daily_ped,
                   ST_Distance(eu.geom, s.geom) AS d,
                   CASE WHEN e.is_trail THEN {COUNTER_REACH_TRAIL_M} ELSE {COUNTER_REACH_STREET_M} END AS reach
              FROM edges_utm eu
              JOIN edges e ON e.id = eu.id
              CROSS JOIN LATERAL (
                  SELECT geom, avg_daily_ped
                    FROM sites
                   WHERE ST_DWithin(eu.geom, sites.geom, {COUNTER_REACH_TRAIL_M})
                   ORDER BY eu.geom <-> sites.geom
                   LIMIT 1
              ) s
        )
        UPDATE edges e
           SET pedestrian_volume = n.avg_daily_ped
                                   * LEAST(1.0, GREATEST(0.0, (n.reach - n.d) / (n.reach - {COUNTER_PLATEAU_M}))),
               crowd_source      = 'ecocounter'
          FROM nearest n
         WHERE n.id = e.id AND n.d < n.reach;
    """)

    # -- crowds: StreetLight override (no-op until data/streetlight is populated)
    step("pedestrian_volume (streetlight)", "crowd", f"""
        UPDATE edges e
           SET pedestrian_volume = s.volume,
               crowd_source      = 'streetlight'
          FROM (
              SELECT DISTINCT ON (eu.id) eu.id, sl.volume
                FROM edges_utm eu
                JOIN streetlight_segments sl
                  ON sl.mode = 'pedestrian' AND sl.day_type = 'all' AND sl.day_part = 'all_day'
                 AND ST_DWithin(eu.geom, sl.geom, {STREETLIGHT_MATCH_M})
               ORDER BY eu.id, ST_Distance(eu.geom, sl.geom)
          ) s
         WHERE s.id = e.id AND s.volume IS NOT NULL;
    """)

    step("crowd_index", "crowd", f"""
        UPDATE edges
           SET crowd_index = LEAST(1.0, GREATEST(0.0, pedestrian_volume / {CROWD_REF_PED_PER_DAY}))
         WHERE pedestrian_volume IS NOT NULL;
    """)

    run_sql(engine, "cleanup scratch tables", """
        DROP TABLE IF EXISTS edge_trail_frac;
        DROP TABLE IF EXISTS canopy_parts;
        DROP TABLE IF EXISTS edges_utm;
        DROP TABLE IF EXISTS edge_sat;
        DROP TABLE IF EXISTS lidar_hull;
        ANALYZE edges;
    """)

    with engine.connect() as conn:
        row = conn.execute(text("""
            SELECT COUNT(*)                                        AS edges,
                   ROUND(AVG(canopy_pct)::numeric, 3)              AS mean_canopy,
                   COUNT(*) FILTER (WHERE is_trail)                AS trail_edges,
                   COUNT(*) FILTER (WHERE trail_priority)          AS priority_edges,
                   COUNT(*) FILTER (WHERE water_proximity_m <= 20) AS near_water_edges,
                   COUNT(*) FILTER (WHERE crowd_source = 'ecocounter')  AS ecocounter_edges,
                   COUNT(*) FILTER (WHERE crowd_source = 'streetlight') AS streetlight_edges,
                   ROUND(MAX(pedestrian_volume)::numeric, 0)       AS max_ped_per_day
              FROM edges
        """)).mappings().one()
    LOG.info("  summary: %s", dict(row))


# ---------------------------------------------------------------------------


def main() -> int:
    skip_osm = os.environ.get("ETL_SKIP_OSM", "0") == "1"
    skip_layers = os.environ.get("ETL_SKIP_LAYERS", "0") == "1"
    skip_weights = os.environ.get("ETL_SKIP_WEIGHTS", "0") == "1"

    engine = create_engine(DATABASE_URL, pool_pre_ping=True)
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))

    t0 = time.perf_counter()
    if not skip_osm:
        load_osm(engine)
    if not skip_layers:
        load_layers(engine)
    if not skip_weights:
        compute_weights(engine)
    LOG.info("ETL finished in %.0fs", time.perf_counter() - t0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
