"""Loop generation: preference-weighted outbound path plus an edge-disjoint return
that is also steered away from running beside the way out."""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable
from itertools import pairwise

import networkx as nx

from . import config
from .graph import RouteGraph


class RoutingError(Exception):
    """Raised when no acceptable loop exists for the request."""


CostFn = Callable[[int, int, dict], float]


def make_cost_fn(shade: float, trail: float, crowd: float) -> CostFn:
    """Edge cost used by Dijkstra: length plus a penalty for each thing the
    runner asked for and the edge lacks.

    shade_idx = min(1, canopy_pct / CANOPY_FULL_SHADE)
    cost = length * (1 + SHADE_PENALTY * shade * (1 - shade_idx)
                       + TRAIL_PENALTY * trail * (1 - is_trail)
                       + CROWD_PENALTY * crowd * crowd_index)

    Additive penalties rather than multiplicative discounts: the earlier
    `max(L * (1 - canopy*shade) * (1 - trail*pref), 0.25 L)` pinned every
    trail edge to the floor once the trail slider was high, so a shaded street
    at the same floor tied with a shaded trail and the shade slider stopped
    mattering; moving a slider up could then lower the very fraction it
    controls. Here each term is monotone in its slider, no floor is needed
    (cost >= length), and the three preferences stay comparable at any
    setting. With all sliders at 0 the cost is exactly the length.
    """
    shade_w = config.SHADE_PENALTY * shade
    trail_w = config.TRAIL_PENALTY * trail
    crowd_w = config.CROWD_PENALTY * crowd
    full = config.CANOPY_FULL_SHADE

    def cost(u: int, v: int, d: dict) -> float:
        shade_idx = min(1.0, d["canopy"] / full)
        lacking = (
            shade_w * (1.0 - shade_idx)
            + trail_w * (0.0 if d["trail"] else 1.0)
            + crowd_w * d["crowd"]
        )
        return d["length"] * (1.0 + lacking)

    return cost


def bearing_deg(x0: float, y0: float, x1: float, y1: float) -> float:
    """Compass bearing from (x0,y0) to (x1,y1) in degrees, 0 = north."""
    dx = (x1 - x0) * math.cos(math.radians((y0 + y1) / 2))
    dy = y1 - y0
    return (math.degrees(math.atan2(dx, dy)) + 360.0) % 360.0


class Reach:
    """Cheapest preference-weighted path from the anchor to every node in H.

    wcost: path cost; wlen: that path's walking length; pred: predecessor map.
    The walking length matters more than the shortest-path distance: with the
    sliders up the outbound leg follows shaded streets and trails and can be far
    longer than the direct route, so the turnaround must be chosen by how far
    the runner will actually go, not how far away the node is.
    """

    def __init__(self, H: nx.Graph, start: int, cost: CostFn) -> None:
        self.H = H
        self.start = start
        self.pred, self.wcost = nx.dijkstra_predecessor_and_distance(H, start, weight=cost)
        self.wlen: dict[int, float] = {start: 0.0}
        for node in sorted(self.wcost, key=self.wcost.__getitem__):
            if node == start:
                continue
            p = self.pred[node][0]
            self.wlen[node] = self.wlen[p] + H[p][node]["length"]

    def path_to(self, node: int) -> list[int]:
        path = [node]
        while path[-1] != self.start:
            path.append(self.pred[path[-1]][0])
        path.reverse()
        return path


def pick_turnarounds(rg: RouteGraph, reach: Reach, half: float) -> list[int]:
    """Candidate turnaround nodes spread across compass sectors and distances.

    Per sector, the band [lo, hi] * half of outbound walking length is cut into
    DISTANCE_BINS equal bins and each bin contributes its most attractive node
    (lowest cost per metre of the outbound path). The bins are fixed, so every
    loop length in every direction is always represented and a small slider
    change cannot make a good turnaround vanish from the pool; only which node
    represents a bin moves, and it moves toward the corridor the sliders now
    favour. Candidates are interleaved bin by bin so truncation to
    MAX_CANDIDATES keeps both spreads.
    """
    lo, hi = config.TURNAROUND_BAND
    bins = config.DISTANCE_BINS
    width = (hi - lo) * half / bins
    sx, sy = rg.xy(reach.start)
    best: dict[tuple[int, int], tuple[float, int]] = {}
    for node, dist in reach.wlen.items():
        if node == reach.start or dist <= 0 or not (lo * half <= dist <= hi * half):
            continue
        x, y = rg.xy(node)
        sector = int(bearing_deg(sx, sy, x, y) // (360 / config.SECTORS))
        b = min(bins - 1, int((dist - lo * half) // width))
        ratio = reach.wcost[node] / dist
        key = (sector, b)
        if key not in best or ratio < best[key][0]:
            best[key] = (ratio, node)

    # Interleave: centre bins first (closest to half), then outward, so that a
    # truncated list still prefers loops near the requested distance.
    centre = (bins - 1) / 2
    bin_order = sorted(range(bins), key=lambda b: abs(b - centre))
    ordered: list[int] = []
    for b in bin_order:
        for sector in range(config.SECTORS):
            hit = best.get((sector, b))
            if hit is not None:
                ordered.append(hit[1])
    return ordered[: config.MAX_CANDIDATES]


def path_edges(path: list[int]) -> Iterable[tuple[int, int]]:
    return pairwise(path)


def path_length(H: nx.Graph, path: list[int]) -> float:
    return sum(H[a][b]["length"] for a, b in path_edges(path))


def path_coords(H: nx.Graph, path: list[int]) -> list[list[float]]:
    coords: list[list[float]] = []
    for a, b in path_edges(path):
        d = H[a][b]
        pts = d["coords"] if d["u"] == a else d["coords"][::-1]
        if coords:
            pts = pts[1:]
        coords.extend([x, y] for x, y in pts)
    return coords


# A path is "along water" when its centreline is within this of a lake, pond,
# or creek. 30 m covers a trail on a reservoir berm (Laurel Creek, Silver
# Lake) whose shoreline polygon sits a few metres off the OSM way.
NEAR_WATER_M = 30.0


def summarise(G: nx.Graph, *paths: list[int]) -> dict:
    total = canopy = trail = priority = winter = crowd = along_water = 0.0
    ped_len = ped_sum = ped_peak = 0.0
    min_water: float | None = None
    for a, b in (e for p in paths for e in path_edges(p)):
        d = G[a][b]
        L = d["length"]
        total += L
        canopy += d["canopy"] * L
        # Metres actually inside the trail buffer, not the whole edge once
        # the boolean flag trips.
        trail += L * float(d.get("trail_frac") or 0.0)
        priority += L if d["priority"] else 0.0
        winter += L if d["winter"] else 0.0
        crowd += d["crowd"] * L
        if d.get("ped") is not None:
            ped_len += L
            ped_sum += d["ped"] * L
            ped_peak = max(ped_peak, d["ped"])
        if d["water"] is not None:
            min_water = d["water"] if min_water is None else min(min_water, d["water"])
            if d["water"] <= NEAR_WATER_M:
                along_water += L
    if total <= 0:
        raise RoutingError("Degenerate loop")
    return {
        "distance_m": round(total, 1),
        "canopy_pct": round(canopy / total, 3),
        "trail_fraction": round(trail / total, 3),
        "priority_trail_fraction": round(priority / total, 3),
        "winter_maintained_fraction": round(winter / total, 3),
        "min_water_proximity_m": None if min_water is None else round(min_water, 1),
        "near_water_fraction": round(along_water / total, 3),
        # length-weighted mean crowd_index over the whole loop (0 where no data)
        "crowd_index": round(crowd / total, 3),
        # share of the loop that has any busyness measurement behind it
        "busyness_coverage": round(ped_len / total, 3),
        # length-weighted mean pedestrians/day over the whole loop (unmeasured
        # stretches count as 0, matching what the cost function penalises);
        # None when nothing on the loop is measured
        "pedestrian_volume": None if ped_len == 0 else round(ped_sum / total),
        "peak_pedestrian_volume": None if ped_len == 0 else round(ped_peak),
    }


def corridor(H: nx.Graph, path: list[int]) -> set[tuple[int, int]]:
    """Grid cells on and directly around a path (see config.RETRACE_CELL_M)."""
    on_path = {c for a, b in path_edges(path) for c in H[a][b]["cells"]}
    return {(x + dx, y + dy) for x, y in on_path for dx in (-1, 0, 1) for dy in (-1, 0, 1)}


def make_return_cost_fn(cost: CostFn, beside: set[tuple[int, int]]) -> CostFn:
    """`cost` plus RETRACE_PENALTY for every metre that lies in `beside`."""

    def return_cost(u: int, v: int, d: dict) -> float:
        cells = d["cells"]
        share = sum(c in beside for c in cells) / len(cells)
        return cost(u, v, d) + config.RETRACE_PENALTY * share * d["length"]

    return return_cost


def evaluate_candidates(
    reach: Reach,
    candidates: list[int],
    cost: CostFn,
    stub_len: float,
    stub_cost: float,
    target: float,
    max_distance_error: float,
) -> tuple[float, list[int], list[int]] | None:
    """Close a loop through each turnaround, return the best (score, out, back).

    The outbound leg is the cheapest path already in `reach`; the return is a
    fresh cheapest path that may not reuse any outbound edge and pays extra for
    running beside one (the opposite sidewalk). Each loop is scored on two terms:
      preference cost = (sum of weighted edge costs) / total length: 1.0 plus
                        a share for every metre that lacks what the sliders
                        ask for and every metre that doubles back beside the
                        way out;
      distance error  = DISTANCE_PENALTY * (|total - target| / target)^2,
                        quadratic so small misses are nearly free and large
                        ones decisive. Loops beyond max_distance_error are dropped.
    """
    H, anchor = reach.H, reach.start
    best: tuple[float, list[int], list[int]] | None = None
    for t in candidates:
        out_path = reach.path_to(t)
        out_cost = reach.wcost[t]
        used = {frozenset(e) for e in path_edges(out_path)}
        return_cost = make_return_cost_fn(cost, corridor(H, out_path))
        R = nx.subgraph_view(H, filter_edge=lambda a, b, _used=used: frozenset((a, b)) not in _used)
        try:
            back_cost, back_path = nx.bidirectional_dijkstra(R, t, anchor, weight=return_cost)
        except nx.NetworkXNoPath:
            continue
        total = 2 * stub_len + path_length(H, out_path) + path_length(H, back_path)
        dist_err = abs(total - target) / target
        if dist_err > max_distance_error:
            continue
        score = (2 * stub_cost + out_cost + back_cost) / total + config.DISTANCE_PENALTY * dist_err**2
        if best is None or score < best[0]:
            best = (score, out_path, back_path)
    return best


def build_loop(
    rg: RouteGraph,
    start_lat: float,
    start_lon: float,
    target_km: float,
    shade: float,
    trail: float,
    crowd: float,
) -> dict:
    """Return a GeoJSON FeatureCollection describing the best loop found."""
    if not rg.is_ready:
        raise RoutingError("Routing graph is empty. Run the ETL pipeline first.")

    start, snap_m = rg.nearest_node(start_lon, start_lat)
    if snap_m > 1500:
        raise RoutingError("Start point is too far from the Kitchener-Waterloo street network.")

    target = target_km * 1000.0

    # Dead-end starts (driveways, cul-de-sacs, trail stubs) are walked out and
    # back along the same stub; the loop proper is anchored at the first node
    # that sits on a cycle.
    stub = rg.approach_stub(
        start, max_len=target * config.MAX_STUB_FRACTION / 2, min_component=config.MIN_LOOP_COMPONENT
    )
    if stub is None:
        raise RoutingError(
            "That start sits deep inside a dead end. Pick a point on a through street or path."
        )
    anchor = stub[-1]
    stub_len = path_length(rg.G, stub)
    loop_target = target - 2 * stub_len
    half = loop_target / 2.0

    # Walking-distance reach from the anchor (metres, no preferences) drives both
    # the search subgraph and the turnaround band. Bridges are excluded: a simple
    # path between two nodes on the same cycle structure never needs one, and
    # this keeps dead-end subtrees out of the candidate pool.
    core = nx.subgraph_view(rg.G, filter_edge=lambda a, b: not rg.is_bridge(a, b))
    reach = nx.single_source_dijkstra_path_length(
        core, anchor, cutoff=loop_target * config.SEARCH_RADIUS_FACTOR, weight="length"
    )
    cc2 = rg.G.nodes[anchor].get("cc2")
    reach = {n: d for n, d in reach.items() if rg.G.nodes[n].get("cc2") == cc2}
    if len(reach) < 2:
        raise RoutingError("No streets found at the requested distance from that point.")

    H = core.subgraph(reach.keys()).copy()
    cost = make_cost_fn(shade, trail, crowd)
    stub_cost = sum(cost(a, b, rg.G[a][b]) for a, b in path_edges(stub))

    # Cheapest preference-weighted path to every node in the search graph, with
    # its walking length. Cost per metre says how shaded / trail-rich the best
    # way to a node is; the length says how far out that way really goes.
    reach_w = Reach(H, anchor, cost)
    candidates = pick_turnarounds(rg, reach_w, half)
    if not candidates:
        raise RoutingError("No streets found at the requested distance from that point.")

    best = evaluate_candidates(
        reach_w, candidates, cost, stub_len, stub_cost, target, config.MAX_DISTANCE_ERROR
    )

    # Fallback for sparse fringes: strong preferences can drag every candidate's
    # cheapest path onto the same few corridors, leaving no edge-disjoint way
    # back. Re-pick turnarounds on plain walking distance (the preference cost
    # still shapes the paths themselves) and accept a looser distance match.
    if best is None:
        reach_plain = Reach(H, anchor, make_cost_fn(0.0, 0.0, 0.0))
        fallback = [c for c in pick_turnarounds(rg, reach_plain, half) if c not in candidates and c in reach_w.wcost]
        best = evaluate_candidates(
            reach_w, fallback, cost, stub_len, stub_cost, target, config.FALLBACK_DISTANCE_ERROR
        )

    if best is None:
        raise RoutingError(
            "Could not close a loop without retracing streets. Try a different start or distance."
        )

    _, out_path, back_path = best
    stub_back = stub[::-1]
    coords = path_coords(rg.G, stub)
    for leg in (out_path, back_path, stub_back):
        coords += path_coords(rg.G, leg)[1:] if coords else path_coords(rg.G, leg)
    props = summarise(rg.G, stub, out_path, back_path, stub_back)
    props.update(
        {
            "target_distance_m": round(target, 1),
            "start_node": start,
            "anchor_node": anchor,
            "approach_stub_m": round(stub_len, 1),
            "turnaround_node": out_path[-1],
            "snap_distance_m": round(snap_m, 1),
            "shade_preference": shade,
            "trail_preference": trail,
            "crowd_preference": crowd,
        }
    )
    sx, sy = rg.xy(start)
    tx, ty = rg.xy(out_path[-1])
    return {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": coords},
                "properties": {"role": "route", **props},
            },
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [sx, sy]},
                "properties": {"role": "start"},
            },
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [tx, ty]},
                "properties": {"role": "turnaround"},
            },
        ],
    }
