"""In-memory routing graph built from the PostGIS `nodes` / `edges` tables."""

from __future__ import annotations

import logging
import math
import time

import networkx as nx
import numpy as np
import pandas as pd
import shapely
from sqlalchemy import text
from sqlalchemy.engine import Engine

from . import config

LOG = logging.getLogger("navigator.graph")

NODE_SQL = "SELECT node_id, ST_X(geom) AS lon, ST_Y(geom) AS lat FROM nodes"
EDGE_SQL = """
    SELECT id, u_id, v_id, length_m, canopy_pct, water_proximity_m,
           is_trail, trail_overlap, trail_priority, winter_maintained, crowd_index,
           pedestrian_volume, crowd_source,
           ST_AsBinary(geom) AS wkb
      FROM edges
"""


def orient(
    coords: list[tuple[float, float]], u_xy: tuple[float, float], v_xy: tuple[float, float]
) -> list[tuple[float, float]]:
    """Return `coords` running from node u to node v.

    osmnx's to_undirected() lists an edge as (u, v) but may keep the geometry
    of the (v, u) twin, so the row order says nothing about the line direction.
    Drawing such a line as u -> v makes the route double back on every edge.
    """

    def d2(a: tuple[float, float], b: tuple[float, float]) -> float:
        return (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2

    forward = d2(coords[0], u_xy) + d2(coords[-1], v_xy)
    backward = d2(coords[0], v_xy) + d2(coords[-1], u_xy)
    return coords if forward <= backward else coords[::-1]


def edge_cells(
    coords: list[tuple[float, float]], mx: float, my: float, size: float
) -> tuple[tuple[int, int], ...]:
    """Grid cells the line passes, one sample per `size` metres or less."""
    cells: list[tuple[int, int]] = []
    for (x0, y0), (x1, y1) in zip(coords, coords[1:]):
        ax, ay, bx, by = x0 * mx, y0 * my, x1 * mx, y1 * my
        n = max(1, math.ceil(math.hypot(bx - ax, by - ay) / size))
        for i in range(n):
            t = (i + 0.5) / n
            cells.append((math.floor((ax + (bx - ax) * t) / size), math.floor((ay + (by - ay) * t) / size)))
    return tuple(dict.fromkeys(cells))


def metres_per_degree(lats: np.ndarray) -> tuple[float, float]:
    """Local equirectangular scale (x, y) around the network's mean latitude."""
    mean_lat = float(np.mean(lats)) if len(lats) else 43.45
    return 111_320.0 * math.cos(math.radians(mean_lat)), 110_540.0


class RouteGraph:
    """Undirected simple graph.

    Parallel OSM edges between the same pair of nodes are collapsed to the
    shortest one and self-loops are dropped; both are irrelevant for loop
    generation and a simple graph makes path reconstruction unambiguous.
    """

    def __init__(self, G: nx.Graph, node_ids: np.ndarray, lons: np.ndarray, lats: np.ndarray):
        self.G = G
        self.node_ids = node_ids
        self.lons = lons
        self.lats = lats
        self._mx, self._my = metres_per_degree(lats)

    # ------------------------------------------------------------------ load

    @classmethod
    def load(cls, engine: Engine) -> "RouteGraph":
        t0 = time.perf_counter()
        with engine.connect() as conn:
            nodes = pd.read_sql(text(NODE_SQL), conn)
            edges = pd.read_sql(text(EDGE_SQL), conn)

        G = nx.Graph()
        node_ids = nodes["node_id"].to_numpy(dtype=np.int64)
        lons = nodes["lon"].to_numpy(dtype=np.float64)
        lats = nodes["lat"].to_numpy(dtype=np.float64)
        G.add_nodes_from(
            (int(n), {"x": float(x), "y": float(y)}) for n, x, y in zip(node_ids, lons, lats)
        )

        mx, my = metres_per_degree(lats)
        if len(edges):
            geoms = shapely.from_wkb(np.array([bytes(b) for b in edges["wkb"]], dtype=object))
            for row, geom in zip(edges.itertuples(index=False), geoms):
                u, v = int(row.u_id), int(row.v_id)
                if u == v or u not in G or v not in G:
                    continue
                length = float(row.length_m)
                existing = G.get_edge_data(u, v)
                if existing is not None and existing["length"] <= length:
                    continue
                water = row.water_proximity_m
                winter = row.winter_maintained
                ped = row.pedestrian_volume
                nu, nv = G.nodes[u], G.nodes[v]
                coords = orient(
                    [(float(x), float(y)) for x, y in np.asarray(geom.coords)],
                    (nu["x"], nu["y"]), (nv["x"], nv["y"]),
                )
                G.add_edge(
                    u, v,
                    id=int(row.id),
                    u=u,
                    length=length,
                    canopy=float(row.canopy_pct or 0.0),
                    water=None if water is None or pd.isna(water) else float(water),
                    trail=bool(row.is_trail),
                    trail_frac=float(row.trail_overlap or 0.0),
                    priority=bool(row.trail_priority),
                    winter=None if winter is None or pd.isna(winter) else bool(winter),
                    crowd=float(row.crowd_index or 0.0),
                    ped=None if ped is None or pd.isna(ped) else float(ped),
                    coords=coords,  # always u -> v
                    cells=edge_cells(coords, mx, my, config.RETRACE_CELL_M),
                )

        # Bridges are edges whose removal disconnects the graph: driveways,
        # cul-de-sacs, path stubs. No edge-disjoint loop can ever cross one, so
        # they are flagged up front and every node is tagged with the id of its
        # 2-edge-connected component (Menger: two edge-disjoint paths exist
        # between a and b exactly when they share a component).
        for u, v in nx.bridges(G):
            G[u][v]["bridge"] = True
        core = nx.subgraph_view(G, filter_edge=lambda a, b: not G[a][b].get("bridge", False))
        for cid, comp in enumerate(nx.connected_components(core)):
            size = len(comp)
            for n in comp:
                G.nodes[n]["cc2"] = cid
                G.nodes[n]["cc2_size"] = size

        LOG.info(
            "graph loaded: %d nodes, %d edges in %.1fs",
            G.number_of_nodes(), G.number_of_edges(), time.perf_counter() - t0,
        )
        return cls(G, node_ids, lons, lats)

    # ------------------------------------------------------------- queries

    @property
    def is_ready(self) -> bool:
        return self.G.number_of_edges() > 0

    def nearest_node(self, lon: float, lat: float) -> tuple[int, float]:
        """Return (node_id, distance_m) of the closest graph node."""
        dx = (self.lons - lon) * self._mx
        dy = (self.lats - lat) * self._my
        d2 = dx * dx + dy * dy
        i = int(np.argmin(d2))
        return int(self.node_ids[i]), float(math.sqrt(d2[i]))

    def xy(self, node: int) -> tuple[float, float]:
        d = self.G.nodes[node]
        return d["x"], d["y"]

    def is_bridge(self, a: int, b: int) -> bool:
        return bool(self.G[a][b].get("bridge", False))

    def loopable(self, node: int, min_component: int) -> bool:
        """True when the node's 2-edge-connected component can host a real loop.

        Tiny cycles (a parking-lot ring, a roundabout) are technically loopable
        but hang off the network by a bridge, so they are treated like dead ends.
        """
        return self.G.nodes[node].get("cc2_size", 1) >= min_component

    def approach_stub(self, start: int, max_len: float, min_component: int) -> list[int] | None:
        """Shortest path from `start` to the nearest node on the loopable network.

        Roughly a quarter of OSM walk nodes are dead ends (driveways, cul-de-sacs,
        trail stubs, parking rings). A loop cannot begin there, so the caller
        walks this stub out, runs the loop from its far end, and walks the same
        stub back. Returns `[start]` when `start` is already loopable and `None`
        when no loopable node lies within `max_len` metres.
        """
        if self.loopable(start, min_component):
            return [start]
        dist, paths = nx.single_source_dijkstra(self.G, start, cutoff=max_len, weight="length")
        anchors = [n for n in dist if self.loopable(n, min_component)]
        if not anchors:
            return None
        return paths[min(anchors, key=dist.__getitem__)]
