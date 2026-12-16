# StreetLight pedestrian volumes (busyness source 2)

Drop StreetLight exports in this folder and re-run the ETL. The folder is
mounted read-only into the `etl` container at `/app/data/streetlight`. Until
files are present the pipeline logs `streetlight: no exports ... skipping` and
busyness comes from the City of Waterloo EcoCounters alone.

## Getting the data

StreetLight is licensed to the University of Waterloo through the Geospatial
Centre. Request it via the centre's "Ask Us" form and ask for a **Segment
Analysis** (or Zone Activity) covering Kitchener–Waterloo with:

- Mode of travel: Pedestrian (Bicycle and All Vehicles are accepted and kept
  for later use, but only Pedestrian drives the routing weight).
- Day types: All Days, Weekday, Weekend Day.
- Day parts: All Day, Early AM, Peak AM, Mid-Day, Peak PM, Late PM.
- Output: shapefile / GeoJSON / GeoPackage **or** CSV plus the zone or segment
  geometry file.

## Accepted layouts

Any of these, in any subfolder:

| Layout | Notes |
| --- | --- |
| `*.shp`, `*.geojson`, `*.gpkg` with attributes | Read directly. |
| `*.csv` with a `WKT` / `geometry` column | Geometry parsed from WKT (EPSG:4326). |
| `*.csv` + sibling geometry file sharing the stem | Joined on the segment / zone ID, e.g. `kw_ped.csv` + `kw_ped_zones.shp`. |

Column names are matched loosely (case-insensitive substrings), so the stock
StreetLight headers work unchanged:

| Field | Recognised headers |
| --- | --- |
| segment id | `Zone ID`, `Segment ID`, `OSM ID`, `ID` |
| name | `Zone Name`, `Segment Name`, `Road Name` |
| mode | `Mode of Travel` (values containing Ped / Bic / Veh) |
| day type | `Day Type` (`0: All Days (M-Su)`, `1: Weekday (M-Th)`, `2: Weekend Day (Sa-Su)`) |
| day part | `Day Part` (`0: All Day`, `1: Early AM`, `2: Peak AM`, `3: Mid-Day`, `4: Peak PM`, `5: Late PM`) |
| volume | `Average Daily Segment Traffic (StL Volume)`, `StL Index`, anything containing `Volume` |

If the export is a relative **StL Index** rather than a calibrated volume, set
`STREETLIGHT_VOLUME_SCALE` in `.env` so the numbers land on a people/day scale
comparable to the EcoCounters (~700/day at Silver Lake Bridge is the busiest
Waterloo sensor).

## Loading

```bash
# layers + busyness weights only (skips OSM and the slow canopy join)
ETL_SKIP_OSM=1 ETL_LAYERS=streetlight ETL_WEIGHT_STAGES=crowd \
  docker compose --profile etl run --rm etl
curl -X POST localhost:8000/api/graph/reload
```

Rows land in `streetlight_segments` (one per segment × mode × day type × day
part, EPSG:26917). The weights stage assigns the `pedestrian / all / all_day`
volume to every OSM edge within 25 m of a segment, which **overrides** the
EcoCounter estimate on those edges (`edges.crowd_source = 'streetlight'`).
`crowd_index` is then `pedestrian_volume / 600` clamped to 0–1, and the router
adds `3 × crowd_index × crowd_preference` (`CROWD_PENALTY` in
`backend/app/config.py`) to the edge's cost per metre.

The other slices are stored but not yet used; they are the hook for a
time-of-day-aware "Avoid Crowds" (same `day_type` / `day_part` vocabulary as
`counter_profiles`).
