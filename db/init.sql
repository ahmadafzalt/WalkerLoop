-- KW Micro-Climate Navigator: PostGIS schema.
-- Runs once when the database volume is first created.

CREATE EXTENSION IF NOT EXISTS postgis;

-- ---------------------------------------------------------------------------
-- Routing graph (read by the API)
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS nodes (
    node_id  BIGINT PRIMARY KEY,
    geom     geometry(Point, 4326) NOT NULL
);
CREATE INDEX IF NOT EXISTS nodes_geom_idx ON nodes USING GIST (geom);

CREATE TABLE IF NOT EXISTS edges (
    id                 BIGSERIAL PRIMARY KEY,
    u_id               BIGINT NOT NULL REFERENCES nodes (node_id) ON DELETE CASCADE,
    v_id               BIGINT NOT NULL REFERENCES nodes (node_id) ON DELETE CASCADE,
    edge_key           INTEGER NOT NULL DEFAULT 0,
    length_m           DOUBLE PRECISION NOT NULL CHECK (length_m >= 0),
    geom               geometry(LineString, 4326) NOT NULL,
    -- OSM way tags (values of merged ways joined with ';')
    highway            TEXT,
    osm_name           TEXT,
    footway            TEXT,   -- 'sidewalk' marks road-side sidewalks
    surface            TEXT,
    -- fraction of the edge under tree canopy or within 8 m of a street tree, 0..1
    canopy_pct         DOUBLE PRECISION NOT NULL DEFAULT 0 CHECK (canopy_pct BETWEEN 0 AND 1),
    -- canopy_pct before the satellite layer is merged in, so that layer can be
    -- refreshed without keeping values from the previous scene
    base_canopy_pct    DOUBLE PRECISION,
    -- metres to the nearest creek or water body; NULL when nothing within 500 m
    water_proximity_m  DOUBLE PRECISION,
    -- share of this edge within 20 m of a municipal/regional trail centreline.
    -- Roads and sidewalks are 0: a street beside a trail is not the trail.
    -- is_trail is the routing flag (overlap >= 0.5). The UI uses the fraction.
    trail_overlap      DOUBLE PRECISION NOT NULL DEFAULT 0 CHECK (trail_overlap BETWEEN 0 AND 1),
    is_trail           BOOLEAN NOT NULL DEFAULT FALSE,
    -- edge follows a City of Waterloo major active-transportation route
    trail_priority     BOOLEAN NOT NULL DEFAULT FALSE,
    -- winter-maintenance flag copied from the nearest Waterloo pathway segment
    winter_maintained  BOOLEAN,
    -- average daily pedestrians assigned from the nearest busyness source
    -- (people/day); NULL when no source covers the edge
    pedestrian_volume  DOUBLE PRECISION CHECK (pedestrian_volume >= 0),
    -- provenance of pedestrian_volume: 'ecocounter' | 'streetlight'
    crowd_source       TEXT CHECK (crowd_source IN ('ecocounter', 'streetlight')),
    -- pedestrian_volume normalised to 0..1 against CROWD_REF_PED_PER_DAY (0 = no data)
    crowd_index        DOUBLE PRECISION NOT NULL DEFAULT 0 CHECK (crowd_index BETWEEN 0 AND 1),
    -- Sentinel-2 L2A NDVI sampled along the edge (leaf-on scene) and the
    -- canopy fraction implied by a LiDAR-fitted linear map of that NDVI.
    sat_ndvi           DOUBLE PRECISION,
    sat_canopy_pct     DOUBLE PRECISION CHECK (sat_canopy_pct IS NULL OR sat_canopy_pct BETWEEN 0 AND 1),
    sat_scene_date     DATE,
    UNIQUE (u_id, v_id, edge_key)
);
CREATE INDEX IF NOT EXISTS edges_geom_idx ON edges USING GIST (geom);
CREATE INDEX IF NOT EXISTS edges_u_idx    ON edges (u_id);
CREATE INDEX IF NOT EXISTS edges_v_idx    ON edges (v_id);

-- ---------------------------------------------------------------------------
-- Staging layers (written by scripts/etl_pipeline.py, all in NAD83 / UTM 17N
-- so that lengths, buffers and distances are in metres)
-- ---------------------------------------------------------------------------

-- Canopy polygons from several sources: Kitchener LiDAR canopy (weight 1) and
-- OSM land cover used as a proxy where no LiDAR exists (woods 1.0, parks 0.45,
-- ...). `weight` is the canopy density assumed inside the polygon.
CREATE TABLE IF NOT EXISTS canopy (
    id     BIGSERIAL PRIMARY KEY,
    source TEXT NOT NULL,
    weight DOUBLE PRECISION NOT NULL DEFAULT 1.0 CHECK (weight BETWEEN 0 AND 1),
    geom   geometry(Geometry, 26917) NOT NULL
);
CREATE INDEX IF NOT EXISTS canopy_source_idx ON canopy (source);
CREATE INDEX IF NOT EXISTS canopy_geom_idx ON canopy USING GIST (geom);

-- Standing trees only (removed / stumped / planned entries are dropped by the ETL).
CREATE TABLE IF NOT EXISTS tree_points (
    id        BIGSERIAL PRIMARY KEY,
    source    TEXT NOT NULL,
    status    TEXT,                       -- publisher's status value as-is
    tree_type TEXT,                       -- Street / Park / Cemetery (Waterloo) or LOCATION (Kitchener)
    dbh_cm    DOUBLE PRECISION,           -- measured trunk diameter, NULL if not recorded
    crown_m   DOUBLE PRECISION,           -- crown radius derived from dbh_cm (see ETL)
    geom      geometry(Point, 26917) NOT NULL
);
CREATE INDEX IF NOT EXISTS tree_points_geom_idx ON tree_points USING GIST (geom);

CREATE TABLE IF NOT EXISTS waterbodies (
    id     BIGSERIAL PRIMARY KEY,
    source TEXT NOT NULL,
    name   TEXT,
    geom   geometry(Geometry, 26917) NOT NULL
);
CREATE INDEX IF NOT EXISTS waterbodies_geom_idx ON waterbodies USING GIST (geom);

CREATE TABLE IF NOT EXISTS creeks (
    id     BIGSERIAL PRIMARY KEY,
    source TEXT NOT NULL,
    name   TEXT,
    geom   geometry(Geometry, 26917) NOT NULL
);
CREATE INDEX IF NOT EXISTS creeks_geom_idx ON creeks USING GIST (geom);

CREATE TABLE IF NOT EXISTS trails (
    id                BIGSERIAL PRIMARY KEY,
    source            TEXT NOT NULL,
    name              TEXT,
    surface           TEXT,
    winter_maintained BOOLEAN,
    priority          BOOLEAN NOT NULL DEFAULT FALSE,
    geom              geometry(Geometry, 26917) NOT NULL
);
CREATE INDEX IF NOT EXISTS trails_geom_idx ON trails USING GIST (geom);
CREATE INDEX IF NOT EXISTS trails_source_idx ON trails (source);

-- ---------------------------------------------------------------------------
-- Busyness source 1: City of Waterloo EcoCounters (hardware trail counters).
-- Two open-data parts joined on LOC_ID: the sensor points and the hourly
-- pedestrian / cyclist counts.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS counter_locations (
    id           BIGSERIAL PRIMARY KEY,
    loc_id       TEXT NOT NULL,
    name         TEXT,
    status       TEXT,             -- Installed | Inactive
    counter_type TEXT,             -- Multi | Cyclists
    wkdy_ped     DOUBLE PRECISION, -- publisher's own weekday / weekend daily averages
    wknd_ped     DOUBLE PRECISION,
    wkdy_bike    DOUBLE PRECISION,
    wknd_bike    DOUBLE PRECISION,
    geom         geometry(Point, 26917) NOT NULL
);
CREATE INDEX IF NOT EXISTS counter_locations_geom_idx ON counter_locations USING GIST (geom);
CREATE INDEX IF NOT EXISTS counter_locations_loc_idx  ON counter_locations (loc_id);

-- One row per sensor per hour (local time, see etl_pipeline.load_counter_counts).
CREATE TABLE IF NOT EXISTS counter_counts (
    id          BIGSERIAL PRIMARY KEY,
    loc_id      TEXT NOT NULL,
    count_ts    TIMESTAMP,
    count_date  DATE,
    ped_count   DOUBLE PRECISION,
    bike_count  DOUBLE PRECISION,
    total_count DOUBLE PRECISION
);
CREATE INDEX IF NOT EXISTS counter_counts_loc_idx ON counter_counts (loc_id);

-- Derived in the weights stage: average daily volumes per sensor per time
-- slice. day_type / day_part follow the StreetLight taxonomy so the two
-- busyness sources can be queried the same way.
--   day_type : all | weekday | weekend
--   day_part : all_day | early_am (00-06) | peak_am (06-10) | mid_day (10-15)
--              | peak_pm (15-19) | late_pm (19-24)
CREATE TABLE IF NOT EXISTS counter_profiles (
    loc_id         TEXT NOT NULL,
    day_type       TEXT NOT NULL,
    day_part       TEXT NOT NULL,
    avg_daily_ped  DOUBLE PRECISION,
    avg_daily_bike DOUBLE PRECISION,
    sample_days    INTEGER NOT NULL,
    PRIMARY KEY (loc_id, day_type, day_part)
);

-- ---------------------------------------------------------------------------
-- Busyness source 2: StreetLight segment volumes (licensed via the UW
-- Geospatial Centre; not public). Loaded from local files dropped into
-- data/streetlight/ -- see data/streetlight/README.md. One row per segment per
-- mode per time slice; the same day_type / day_part vocabulary as above.
-- Empty until the export is provided; the weights stage skips it when empty.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS streetlight_segments (
    id          BIGSERIAL PRIMARY KEY,
    segment_id  TEXT,
    name        TEXT,
    mode        TEXT NOT NULL CHECK (mode IN ('pedestrian', 'bicycle', 'vehicle')),
    day_type    TEXT NOT NULL,
    day_part    TEXT NOT NULL,
    volume      DOUBLE PRECISION,  -- average daily segment volume for the slice
    source_file TEXT,
    geom        geometry(Geometry, 26917) NOT NULL
);
CREATE INDEX IF NOT EXISTS streetlight_segments_geom_idx ON streetlight_segments USING GIST (geom);
CREATE INDEX IF NOT EXISTS streetlight_segments_slice_idx ON streetlight_segments (mode, day_type, day_part);
