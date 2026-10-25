"use client";

import { useMemo } from "react";
import Map, {
  Layer,
  Marker,
  NavigationControl,
  ScaleControl,
  Source,
  type LayerProps,
  type MapLayerMouseEvent,
} from "react-map-gl";
import type { RouteFeatureCollection, StartPoint } from "@/lib/types";

const KW_CENTER = { longitude: -80.493, latitude: 43.45, zoom: 12.2 };

const EMPTY: RouteFeatureCollection = { type: "FeatureCollection", features: [] };

const ROUTE_BLUE = "#0a84ff";

const casingLayer: LayerProps = {
  id: "route-casing",
  type: "line",
  filter: ["==", ["geometry-type"], "LineString"],
  layout: { "line-join": "round", "line-cap": "round" },
  paint: { "line-color": "#ffffff", "line-width": 11, "line-opacity": 0.9 },
};

const routeLayer: LayerProps = {
  id: "route-line",
  type: "line",
  filter: ["==", ["geometry-type"], "LineString"],
  layout: { "line-join": "round", "line-cap": "round" },
  paint: { "line-color": ROUTE_BLUE, "line-width": 6.5 },
};

const turnaroundLayer: LayerProps = {
  id: "route-turnaround",
  type: "circle",
  filter: ["==", ["get", "role"], "turnaround"],
  paint: {
    "circle-radius": 6,
    "circle-color": "#ffffff",
    "circle-stroke-color": ROUTE_BLUE,
    "circle-stroke-width": 3,
  },
};

interface Props {
  token: string;
  start: StartPoint | null;
  route: RouteFeatureCollection | null;
  onMapClick: (lng: number, lat: number) => void;
  onMapError?: (message: string) => void;
}

export default function RouteMap({ token, start, route, onMapClick, onMapError }: Props) {
  const data = useMemo(() => route ?? EMPTY, [route]);

  return (
    <div className="map">
      <Map
        mapboxAccessToken={token}
        initialViewState={KW_CENTER}
        mapStyle="mapbox://styles/mapbox/streets-v12"
        cursor="crosshair"
        onClick={(e: MapLayerMouseEvent) => onMapClick(e.lngLat.lng, e.lngLat.lat)}
        onError={(e) => {
          const msg = e.error?.message ?? "";
          if (/401|403|unauthori[sz]ed|access token|forbidden/i.test(msg)) {
            onMapError?.(
              "Mapbox rejected the access token. Set a valid NEXT_PUBLIC_MAPBOX_TOKEN in .env and run `docker compose up -d frontend`."
            );
          } else if (msg) {
            onMapError?.(msg);
          }
        }}
        attributionControl={true}
        reuseMaps
      >
        <NavigationControl position="top-right" showCompass={false} />
        <ScaleControl position="bottom-right" unit="metric" />

        <Source id="route" type="geojson" data={data}>
          <Layer {...casingLayer} />
          <Layer {...routeLayer} />
          <Layer {...turnaroundLayer} />
        </Source>

        {start && (
          <Marker longitude={start.lng} latitude={start.lat} anchor="center">
            <div className="pin-start" role="img" aria-label="Start and end of loop" />
          </Marker>
        )}
      </Map>
    </div>
  );
}
