"use client";

import dynamic from "next/dynamic";
import { useCallback, useEffect, useRef, useState } from "react";
import ControlPanel from "./ControlPanel";
import { requestLoop } from "@/lib/api";
import type { RouteFeatureCollection, RouteProperties, StartPoint } from "@/lib/types";

// mapbox-gl touches `window`, so the map only renders on the client.
const RouteMap = dynamic(() => import("./RouteMap"), { ssr: false });

const MAPBOX_TOKEN = process.env.NEXT_PUBLIC_MAPBOX_TOKEN ?? "";

const DEBOUNCE_MS = 350;

export default function Navigator() {
  const [distanceKm, setDistanceKm] = useState(5);
  const [shade, setShade] = useState(0.7);
  const [trail, setTrail] = useState(0.5);
  const [crowd, setCrowd] = useState(0);
  const [start, setStart] = useState<StartPoint | null>(null);
  const [route, setRoute] = useState<RouteFeatureCollection | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [mapError, setMapError] = useState<string | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const routedStartRef = useRef<StartPoint | null>(null);

  const fetchRoute = useCallback(
    async (point: StartPoint) => {
      abortRef.current?.abort();
      const controller = new AbortController();
      abortRef.current = controller;
      setLoading(true);
      setError(null);
      try {
        const fc = await requestLoop(
          {
            start_lat: point.lat,
            start_lon: point.lng,
            target_distance_km: distanceKm,
            shade_preference: shade,
            trail_preference: trail,
            crowd_preference: crowd,
          },
          controller.signal
        );
        setRoute(fc);
      } catch (err) {
        if ((err as Error).name === "AbortError") return;
        setRoute(null);
        setError((err as Error).message);
      } finally {
        if (abortRef.current === controller) setLoading(false);
      }
    },
    [distanceKm, shade, trail, crowd]
  );

  const handleMapClick = useCallback((lng: number, lat: number) => setStart({ lng, lat }), []);

  // The only place a route is requested: at once for a new pin, debounced when
  // a control changes under an existing one.
  useEffect(() => {
    if (!start) return;
    const delay = routedStartRef.current === start ? DEBOUNCE_MS : 0;
    const id = window.setTimeout(() => {
      routedStartRef.current = start;
      void fetchRoute(start);
    }, delay);
    return () => window.clearTimeout(id);
    // fetchRoute changes identity whenever a control changes.
  }, [fetchRoute, start]);

  const stats =
    (route?.features.find((f) => f.properties.role === "route")?.properties as
      | RouteProperties
      | undefined) ?? null;

  if (!MAPBOX_TOKEN || MAPBOX_TOKEN.startsWith("pk.your_")) {
    return (
      <div className="notice">
        <div>
          <p style={{ margin: "0 0 10px", fontWeight: 600 }}>Mapbox token needed</p>
          Set <code>NEXT_PUBLIC_MAPBOX_TOKEN</code> in <code>.env</code> to your public token
          (starts with <code>pk.</code>, free at account.mapbox.com), then run{" "}
          <code>docker compose up -d frontend</code>.
        </div>
      </div>
    );
  }

  return (
    <div className="app">
      <RouteMap
        token={MAPBOX_TOKEN}
        start={start}
        route={route}
        onMapClick={handleMapClick}
        onMapError={setMapError}
      />
      {mapError && (
        <div className="banner" role="alert">
          {mapError}
        </div>
      )}
      <ControlPanel
        distanceKm={distanceKm}
        shade={shade}
        trail={trail}
        crowd={crowd}
        onDistanceChange={setDistanceKm}
        onShadeChange={setShade}
        onTrailChange={setTrail}
        onCrowdChange={setCrowd}
        loading={loading}
        error={error}
        stats={stats}
      />
      {!start && (
        <div className="chip" role="status">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            <path d="M12 22s7-6.2 7-12a7 7 0 1 0-14 0c0 5.8 7 12 7 12Z" />
            <circle cx="12" cy="10" r="2.5" />
          </svg>
          Tap the map to set your start
        </div>
      )}
    </div>
  );
}
