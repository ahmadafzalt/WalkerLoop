# Sentinel-2 (Kitchener–Waterloo)

Leaf-on **NDVI** used as a measured vegetation / shade layer where the City of
Waterloo has no canopy polygons.

## What is here

The ETL writes (git-ignored rasters):

- `leaf_on_ndvi.tif` — 10 m NDVI, EPSG:26917, cloud-masked
- `leaf_on_metadata.json` — STAC id, date, cloud cover

Acquisition is **Element 84 Earth Search** (`sentinel-2-c1-l2a` on AWS Open
Data): bands B04 (red), B08 (NIR), SCL. The reflectance offset published with
each band (−1000 DN) is applied before NDVI is computed; a cached raster written
by code that did not do this is downloaded again automatically. No Copernicus
login. The same scenes
are on the [Copernicus Data Space](https://browser.dataspace.copernicus.eu)
as Sentinel-2 L2A tile `T17TNJ`.

## Refresh

```bash
# re-download the scene and recompute edge sat_ndvi / sat_canopy_pct
rm -f data/sentinel/leaf_on_ndvi.tif
ETL_SKIP_OSM=1 ETL_SKIP_LAYERS=1 ETL_WEIGHT_STAGES=sentinel \
  docker compose --profile etl run --rm etl
curl -X POST localhost:8000/api/graph/reload
```

`sat_canopy_pct` is a linear map of NDVI fitted on edges inside Kitchener’s
2019 LiDAR canopy hull. LiDAR stays authoritative there; elsewhere
`canopy_pct = max(canopy_pct, sat_canopy_pct)`.
