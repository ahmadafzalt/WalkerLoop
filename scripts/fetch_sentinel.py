"""Download a Sentinel-2 L2A window over Kitchener–Waterloo and write NDVI.

Uses Element 84 Earth Search (AWS Open Data COGs). No Copernicus login.
Default scene: lowest-cloud leaf-on tile T17TNJ in Jun–Aug (prefers 2025, then 2024).

    python scripts/fetch_sentinel.py
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import requests

LOG = logging.getLogger("etl.sentinel")

# An edge counts as surveyed when LiDAR canopy lies this close to it. The convex
# hull alone also spans ground the survey never covered.
LIDAR_NEAR_M = 100

STAC_SEARCH = "https://earth-search.aws.element84.com/v1/search"
COLLECTION = "sentinel-2-c1-l2a"
# Kitchener + Waterloo urban area (WGS84).
KW_BBOX = (-80.62, 43.36, -80.40, 43.55)
# SCL classes treated as invalid for a vegetation index (ESA Scene Classification).
SCL_MASK = {0, 1, 3, 8, 9, 10}  # nodata, saturated, cloud shadow, cloud, cirrus
# Stored with the cached raster; bump when the NDVI computation changes so that
# rasters written by older code are downloaded again.
# 2: the band offset is applied (version 1 files carry no number).
NDVI_VERSION = 2


def sentinel_dir() -> Path:
    # `or`: .env.example ships SENTINEL_DIR empty, which would mean the cwd.
    return Path(os.environ.get("SENTINEL_DIR") or "/app/data/sentinel")


def search_leaf_on(max_cloud: float = 5.0) -> dict:
    """Return the clearest leaf-on STAC item covering KW."""
    windows = (
        "2025-06-01T00:00:00Z/2025-08-31T23:59:59Z",
        "2024-06-01T00:00:00Z/2024-08-31T23:59:59Z",
    )
    best = None
    for dt in windows:
        body = {
            "collections": [COLLECTION],
            "bbox": list(KW_BBOX),
            "datetime": dt,
            "query": {"eo:cloud_cover": {"lt": max_cloud}},
            "limit": 20,
            "sortby": [{"field": "properties.eo:cloud_cover", "direction": "asc"}],
        }
        r = requests.post(STAC_SEARCH, json=body, timeout=90)
        r.raise_for_status()
        feats = r.json().get("features") or []
        if feats:
            best = feats[0]
            break
    if best is None:
        raise RuntimeError("No Sentinel-2 L2A scene under the cloud cap over KW")
    return best


def _read_window(href: str, bbox_wgs84: tuple[float, float, float, float]):
    import rasterio
    from rasterio.windows import from_bounds
    from rasterio.warp import transform_bounds

    with rasterio.open(href) as src:
        left, bottom, right, top = transform_bounds("EPSG:4326", src.crs, *bbox_wgs84)
        window = from_bounds(left, bottom, right, top, transform=src.transform)
        data = src.read(1, window=window, boundless=True, fill_value=src.nodata or 0)
        transform = src.window_transform(window)
        return data, transform, src.crs, src.dtypes[0]


def band_offset(asset: dict) -> float:
    """Additive offset of a reflectance band in DN units (normally -1000).

    Collection 1 COGs hold reflectance * 10000 + 1000; the STAC item says so as
    scale 0.0001 / offset -0.1. A constant scale cancels out of NDVI, an offset
    does not: left in, it squeezes dense canopy from ~0.9 down to ~0.65.
    """
    bands = asset.get("raster:bands") or []
    if not bands:
        LOG.warning("  STAC asset has no raster:bands; assuming no reflectance offset")
        return 0.0
    return float(bands[0].get("offset") or 0.0) / float(bands[0].get("scale") or 1e-4)


def compute_ndvi(
    red: np.ndarray, nir: np.ndarray, masked: np.ndarray, red_offset: float, nir_offset: float
) -> np.ndarray:
    """NDVI from raw band DNs; NaN where nodata (DN 0) or `masked`."""
    valid = (red > 0) & (nir > 0) & ~masked
    # Very dark pixels can fall below zero once the offset is applied.
    red_f = np.maximum(red.astype(np.float32) + red_offset, 1.0)
    nir_f = np.maximum(nir.astype(np.float32) + nir_offset, 1.0)
    return np.where(valid, (nir_f - red_f) / (nir_f + red_f), np.nan).astype(np.float32)


def write_ndvi(item: dict, out_dir: Path) -> Path:
    """Clip red/NIR/SCL to KW, mask clouds, write a 10 m NDVI GeoTIFF."""
    import rasterio
    from rasterio.enums import Resampling
    from rasterio.warp import reproject, calculate_default_transform

    red, transform, crs, _ = _read_window(item["assets"]["red"]["href"], KW_BBOX)
    nir, _, _, _ = _read_window(item["assets"]["nir"]["href"], KW_BBOX)
    scl, scl_transform, scl_crs, _ = _read_window(item["assets"]["scl"]["href"], KW_BBOX)

    scl10 = np.empty(red.shape, dtype=np.uint8)
    reproject(
        source=scl,
        destination=scl10,
        src_transform=scl_transform,
        src_crs=scl_crs,
        dst_transform=transform,
        dst_crs=crs,
        resampling=Resampling.nearest,
    )
    ndvi = compute_ndvi(
        red, nir, np.isin(scl10, list(SCL_MASK)),
        band_offset(item["assets"]["red"]), band_offset(item["assets"]["nir"]),
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    tif = out_dir / "leaf_on_ndvi.tif"
    # Reproject to NAD83 / UTM 17N so sampling matches edges_utm.
    dst_crs = "EPSG:26917"
    dst_transform, w, h = calculate_default_transform(crs, dst_crs, ndvi.shape[1], ndvi.shape[0], *rasterio.transform.array_bounds(ndvi.shape[0], ndvi.shape[1], transform))
    dst = np.full((h, w), np.nan, dtype=np.float32)
    reproject(
        source=ndvi,
        destination=dst,
        src_transform=transform,
        src_crs=crs,
        dst_transform=dst_transform,
        dst_crs=dst_crs,
        src_nodata=np.nan,
        dst_nodata=np.nan,
        resampling=Resampling.bilinear,
    )
    profile = {
        "driver": "GTiff",
        "height": h,
        "width": w,
        "count": 1,
        "dtype": "float32",
        "crs": dst_crs,
        "transform": dst_transform,
        "nodata": np.nan,
        "compress": "deflate",
        "tiled": True,
    }
    with rasterio.open(tif, "w", **profile) as dst_ds:
        dst_ds.write(dst, 1)

    props = item["properties"]
    meta = {
        "stac_id": item["id"],
        "collection": COLLECTION,
        "catalog": STAC_SEARCH,
        "datetime": props.get("datetime"),
        "cloud_cover": props.get("eo:cloud_cover"),
        "mgrs_tile": props.get("grid:code") or props.get("s2:mgrs_tile"),
        "bbox_wgs84": list(KW_BBOX),
        "bands": ["B04 red", "B08 nir", "SCL"],
        "index": "NDVI = (B08-B04)/(B08+B04) on offset-corrected reflectance, SCL-masked",
        "ndvi_version": NDVI_VERSION,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }
    (out_dir / "leaf_on_metadata.json").write_text(json.dumps(meta, indent=2))
    LOG.info("  wrote %s (%s, cloud %.3f%%)", tif, item["id"], float(props.get("eo:cloud_cover") or 0))
    return tif


def read_meta(out_dir: Path) -> dict:
    path = out_dir / "leaf_on_metadata.json"
    return json.loads(path.read_text()) if path.exists() else {}


def ensure_scene(out_dir: Path | None = None) -> Path:
    out_dir = out_dir or sentinel_dir()
    tif = out_dir / "leaf_on_ndvi.tif"
    cached = tif.exists() and tif.stat().st_size > 1000
    if cached and read_meta(out_dir).get("ndvi_version") == NDVI_VERSION:
        LOG.info("  using cached %s", tif)
        return tif
    if cached:
        LOG.info("  cached %s was computed by older code; downloading again", tif)
    try:
        item = search_leaf_on()
        LOG.info("  scene %s cloud=%s", item["id"], item["properties"].get("eo:cloud_cover"))
        return write_ndvi(item, out_dir)
    except Exception as exc:
        if not cached:
            raise
        LOG.warning("  download failed (%s); using the older cached raster", exc)
        return tif


def sample_edges(engine, tif_path: Path) -> None:
    """Write sat_ndvi / sat_canopy_pct on every edge by sampling the NDVI raster.

    Shade conversion is fitted on edges that already have a LiDAR-backed
    canopy_pct (inside the 2019 Kitchener hull): sat_canopy = clip(a + b*ndvi).
    """
    import rasterio
    from shapely import wkb as shapely_wkb

    with rasterio.open(tif_path) as src:
        ndvi = src.read(1)
        transform = src.transform
        h, w = ndvi.shape

        def sample_line(geom) -> float | None:
            if geom is None or geom.is_empty:
                return None
            length = geom.length
            n = max(2, int(length / 10.0) + 1)
            vals = []
            for i in range(n):
                p = geom.interpolate(0 if n == 1 else i / (n - 1), normalized=True)
                col, row = ~transform * (p.x, p.y)
                c, r = int(col), int(row)
                if 0 <= r < h and 0 <= c < w:
                    v = ndvi[r, c]
                    if np.isfinite(v):
                        vals.append(float(v))
            if not vals:
                return None
            return float(np.mean(vals))

        rows = []
        with engine.connect() as conn:
            result = conn.execute(
                __import__("sqlalchemy").text(
                    "SELECT id, ST_AsBinary(ST_Transform(geom, 26917)) AS wkb FROM edges"
                )
            )
            for rec in result:
                geom = shapely_wkb.loads(bytes(rec.wkb))
                v = sample_line(geom)
                if v is not None:
                    rows.append((int(rec.id), v))

    if not rows:
        LOG.warning("  no edges overlapped the Sentinel-2 window")
        return

    ids, ndvis = zip(*rows)
    ndvis = np.asarray(ndvis, dtype=np.float64)

    # Fit sat_canopy = a + b * ndvi on Kitchener LiDAR-backed edges.
    from sqlalchemy import text

    with engine.connect() as conn:
        # Bare streets belong in the fit. Leaving them out teaches it that every
        # street has some canopy, and it then reports shade where there is none.
        cal_rows = conn.execute(text(f"""
            WITH hull AS (
                SELECT ST_ConvexHull(ST_Collect(geom)) g
                  FROM canopy WHERE source = 'kitchener_canopy_2019'
            )
            SELECT e.id, e.canopy_pct
              FROM edges e
              JOIN edges_utm eu ON eu.id = e.id
              JOIN hull ON ST_Within(eu.geom, hull.g)
             WHERE EXISTS (
                SELECT 1 FROM canopy c
                 WHERE c.source = 'kitchener_canopy_2019'
                   AND ST_DWithin(eu.geom, c.geom, {LIDAR_NEAR_M})
             )
        """)).fetchall()
    cal_map = {int(r.id): float(r.canopy_pct) for r in cal_rows}
    xs, ys = [], []
    for i, v in zip(ids, ndvis):
        if i in cal_map:
            xs.append(v)
            ys.append(cal_map[i])
    if len(xs) >= 50:
        b, a = np.polyfit(xs, ys, 1)
        LOG.info("  NDVI->canopy fit on %d LiDAR-backed edges: %.3f + %.3f*ndvi", len(xs), a, b)
    else:
        # Vegetation NDVI ~0.2 (sparse) to ~0.75 (closed canopy).
        a, b = -0.15 / 0.55, 1.0 / 0.55
        LOG.warning("  too few calibration edges (%d); using NDVI 0.20–0.75 -> 0–1", len(xs))

    sat_canopy = np.clip(a + b * ndvis, 0.0, 1.0)

    import io
    from sqlalchemy import text as sql_text

    scene_date = (read_meta(tif_path.parent).get("datetime") or "")[:10] or None

    with engine.begin() as conn:
        conn.execute(sql_text("DROP TABLE IF EXISTS edge_sat"))
        conn.execute(sql_text(
            "CREATE TABLE edge_sat (id BIGINT PRIMARY KEY, ndvi DOUBLE PRECISION, sat_canopy DOUBLE PRECISION)"
        ))
    buf = io.StringIO()
    for i, n, s in zip(ids, ndvis, sat_canopy):
        buf.write(f"{int(i)}\t{float(n)}\t{float(s)}\n")
    buf.seek(0)
    raw = engine.raw_connection()
    try:
        cur = raw.cursor()
        cur.copy_from(buf, "edge_sat", columns=("id", "ndvi", "sat_canopy"))
        raw.commit()
    finally:
        raw.close()

    with engine.begin() as conn:
        conn.execute(sql_text("""
            UPDATE edges e
               SET sat_ndvi = s.ndvi,
                   sat_canopy_pct = s.sat_canopy,
                   sat_scene_date = CAST(:d AS date)
              FROM edge_sat s
             WHERE s.id = e.id
        """), {"d": scene_date})


def merge_canopy(engine) -> None:
    """Raise canopy_pct to sat_canopy_pct on edges outside the LiDAR hull.

    With no LiDAR loaded the hull is NULL and every edge counts as outside.
    """
    from sqlalchemy import text as sql_text

    with engine.begin() as conn:
        # Canopy polygons are already 26917. Build the hull once; sample against
        # edges_utm (indexed, already metric) so we do not transform 100k edges.
        conn.execute(sql_text("""
            DROP TABLE IF EXISTS lidar_hull;
            CREATE TABLE lidar_hull AS
                SELECT ST_ConvexHull(ST_Collect(geom)) AS g
                  FROM canopy WHERE source = 'kitchener_canopy_2019';
            CREATE INDEX lidar_hull_g_idx ON lidar_hull USING GIST (g);
        """))
        conn.execute(sql_text("""
            UPDATE edges e
               SET canopy_pct = LEAST(1.0, GREATEST(e.canopy_pct, e.sat_canopy_pct))
              FROM edges_utm eu, lidar_hull h
             WHERE eu.id = e.id
               AND e.sat_canopy_pct IS NOT NULL
               AND (h.g IS NULL OR NOT ST_Within(eu.geom, h.g))
        """))
        n = conn.execute(sql_text("SELECT count(*) FROM edges WHERE sat_ndvi IS NOT NULL")).scalar()
        mean_w = conn.execute(sql_text("""
            SELECT round(avg(canopy_pct)::numeric, 3)
              FROM edges
             WHERE ST_X(ST_Centroid(geom)) < -80.50
               AND ST_Y(ST_Centroid(geom)) > 43.47
        """)).scalar()
    LOG.info("  sat_ndvi on %d edges; Waterloo-ish mean canopy now %s", n, mean_w)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
    ensure_scene()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
