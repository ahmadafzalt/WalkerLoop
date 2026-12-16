"""Smoke test: load the routing graph from PostGIS and build loops from a few
known Kitchener-Waterloo starts. Prints one line per loop and exits non-zero
if any request fails or misses its distance badly.

    docker compose run --rm --no-deps -v ./scripts:/app/scripts backend python scripts/check_routes.py
"""

from __future__ import annotations

import sys
import time

from sqlalchemy import create_engine

sys.path.insert(0, "/app")
from app import config  # noqa: E402
from app.graph import RouteGraph  # noqa: E402
from app.routing import RoutingError, build_loop  # noqa: E402

STARTS = {
    "Uptown Waterloo": (43.4643, -80.5204),
    "Waterloo Park": (43.4669, -80.5306),
    "Downtown Kitchener": (43.4516, -80.4925),
    "Victoria Park": (43.4479, -80.4994),
    "Laurel Creek": (43.4800, -80.5650),
    "K-W boundary (King St)": (43.4580, -80.5050),
}
CASES = [
    (5.0, 0.7, 0.5, 0.0),
    (10.0, 1.0, 1.0, 1.0),
    (2.0, 0.0, 0.0, 0.0),
]


def main() -> int:
    engine = create_engine(config.DATABASE_URL)
    rg = RouteGraph.load(engine)
    print(f"graph: {rg.G.number_of_nodes()} nodes, {rg.G.number_of_edges()} edges")
    bad = 0
    for name, (lat, lon) in STARTS.items():
        for km, shade, trail, crowd in CASES:
            t0 = time.perf_counter()
            try:
                fc = build_loop(rg, lat, lon, km, shade, trail, crowd)
            except RoutingError as exc:
                print(f"FAIL {name:24s} {km:4.1f} km: {exc}")
                bad += 1
                continue
            p = fc["features"][0]["properties"]
            coords = fc["features"][0]["geometry"]["coordinates"]
            closed = coords[0] == coords[-1]
            err = abs(p["distance_m"] - km * 1000) / (km * 1000)
            ok = closed and err <= config.FALLBACK_DISTANCE_ERROR
            bad += not ok
            print(
                f"{'ok  ' if ok else 'BAD '}{name:24s} {km:4.1f} km -> {p['distance_m'] / 1000:5.2f} km "
                f"canopy {p['canopy_pct']:.2f} trail {p['trail_fraction']:.2f} "
                f"crowd {p['crowd_index']:.2f} closed={closed} {time.perf_counter() - t0:4.1f}s"
            )
    print("failures:", bad)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
