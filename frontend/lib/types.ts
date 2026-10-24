export interface LoopParams {
  start_lat: number;
  start_lon: number;
  target_distance_km: number;
  shade_preference: number;
  trail_preference: number;
  crowd_preference: number;
}

export interface RouteProperties {
  role: "route";
  distance_m: number;
  target_distance_m: number;
  canopy_pct: number;
  trail_fraction: number;
  priority_trail_fraction: number;
  winter_maintained_fraction: number;
  min_water_proximity_m: number | null;
  /** share of the loop whose centreline is within 30 m of a lake, pond, or creek */
  near_water_fraction: number;
  crowd_index: number;
  /** share of the loop with a busyness measurement behind it, 0..1 */
  busyness_coverage: number;
  /** loop-wide mean pedestrians/day; unmeasured stretches count as 0 */
  pedestrian_volume: number | null;
  peak_pedestrian_volume: number | null;
  approach_stub_m: number;
  snap_distance_m: number;
}

export type RouteFeatureCollection = GeoJSON.FeatureCollection<
  GeoJSON.LineString | GeoJSON.Point,
  RouteProperties | { role: "start" | "turnaround" }
>;

export interface StartPoint {
  lng: number;
  lat: number;
}
