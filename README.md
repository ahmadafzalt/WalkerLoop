# WalkerLoop

Pick a spot in Kitchener–Waterloo, say how far you want to go, and get a walking or running loop that brings you back to where you started. Three sliders decide what kind of loop: more shade, more trail, fewer people.

Most route planners look for the shortest way. On a hot day the one with trees is nicer, so this one scores every street and path in both cities by how shaded it is, whether it's an actual trail, and how busy it gets.

## Running it

You need Docker and a free [Mapbox](https://account.mapbox.com) public token.

```bash
cp .env.example .env          # then paste your token into NEXT_PUBLIC_MAPBOX_TOKEN
docker compose up -d
docker compose --profile etl run --rm etl
curl -X POST localhost:8000/api/graph/reload
```

Open http://localhost:3000 and click the map.

The third line downloads all the map data and fills the database. It's slow the first time, but you only need it once. If the map loads and you see "Routing graph is empty", that step hasn't finished.

## How a loop gets picked

Every edge in the network costs its length, plus a penalty for each thing you asked for that it doesn't have. With all the sliders at zero, that's just distance.

From your start, the router finds the cheapest way to a spread of turnaround points in every direction, roughly half your distance away. For each one it looks for a different way home, never reusing a stretch and avoiding the opposite sidewalk where it can. The best mix of low cost and right distance wins.

If you start on a dead end, you walk out of it and back in the same way. There's no other option.

The weights are all in `backend/app/config.py`, with notes on why each one is what it is.

## Where the data comes from

| What | Source |
| --- | --- |
| Streets and paths | OpenStreetMap |
| Tree canopy, Kitchener | City LiDAR survey, 2019 |
| Tree canopy, Waterloo | Street tree inventory, mapped woods and parks, Sentinel-2 satellite imagery |
| Trails and water | Cities of Kitchener and Waterloo, Region of Waterloo |
| How busy it is | City of Waterloo trail counters, 2014–2021 |

StreetLight pedestrian volumes can be added if you have a licence. See `data/streetlight/README.md`.

## Reloading part of the data

A full load isn't needed for every change. These skip the parts you don't want:

```bash
# only recompute the crowd numbers
ETL_SKIP_OSM=1 ETL_SKIP_LAYERS=1 ETL_WEIGHT_STAGES=crowd docker compose --profile etl run --rm etl

# only reload Waterloo's trails, then redo the trail scores
ETL_SKIP_OSM=1 ETL_LAYERS=trails_waterloo_pathways ETL_WEIGHT_STAGES=trails docker compose --profile etl run --rm etl
```

Call `/api/graph/reload` afterwards so the API picks up the new numbers.

## Known gaps

- Shade is better measured in Kitchener than in Waterloo, which has no LiDAR canopy data.
- Crowd data only exists near Waterloo's counters. Everywhere else counts as quiet, which isn't always true.
- "Cleared in winter" only covers Waterloo. Kitchener doesn't publish it.
- Shade doesn't change with the time of day. It's tree cover, not where the shadow falls at 5 pm.

## Layout

```
backend/    FastAPI app and the router
frontend/   Next.js map
scripts/    data loading
db/         database schema
data/       local data files (mostly git-ignored)
```

Map data © OpenStreetMap contributors. Contains modified Copernicus Sentinel data, 2025.
