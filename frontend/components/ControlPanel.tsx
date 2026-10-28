"use client";

import { useState, type CSSProperties } from "react";
import Slider from "./Slider";
import type { RouteProperties } from "@/lib/types";

interface Props {
  distanceKm: number;
  shade: number;
  trail: number;
  crowd: number;
  onDistanceChange: (v: number) => void;
  onShadeChange: (v: number) => void;
  onTrailChange: (v: number) => void;
  onCrowdChange: (v: number) => void;
  loading: boolean;
  error: string | null;
  stats: RouteProperties | null;
}

const MIN_KM = 1;
const MAX_KM = 20;
const STEP_KM = 0.5;

const pct = (v: number) => `${Math.round(v * 100)}%`;
const clampKm = (v: number) => Math.min(MAX_KM, Math.max(MIN_KM, Math.round(v * 2) / 2));

function Stat({
  value,
  label,
  hint,
  accent,
}: {
  value: string;
  label: string;
  hint?: string;
  accent: string;
}) {
  return (
    <div className="stat" title={hint} style={{ "--accent": accent } as CSSProperties}>
      <span className="stat-value">{value}</span>
      <span className="stat-label">
        <span className="dot" aria-hidden="true" />
        {label}
      </span>
    </div>
  );
}

function waterStat(stats: RouteProperties): { value: string; label: string; hint: string } {
  const along = stats.near_water_fraction ?? 0;
  const closest = stats.min_water_proximity_m;
  const hint =
    "Share of the loop within 30 m of a mapped lake, pond, or creek. " +
    (closest == null
      ? "Nothing within 500 m."
      : closest < 1
        ? "The path touches the shoreline."
        : `Closest water is ${Math.round(closest)} m away.`);
  if (along >= 0.05) return { value: pct(along), label: "Along water", hint };
  if (closest == null) return { value: "—", label: "No water nearby", hint };
  if (closest < 5) return { value: "On shore", label: "Closest water", hint };
  return { value: `${Math.round(closest)} m`, label: "From water", hint };
}

function crowdStat(stats: RouteProperties): { value: string; label: string; hint: string } {
  const measured = Math.round((stats.busyness_coverage ?? 0) * 100);
  const peak = stats.peak_pedestrian_volume;
  const hint =
    "City of Waterloo EcoCounter average daily walkers (2014–2021; the public feed stopped). " +
    "Uncounted stretches count as 0, so a loop that only clips a sensor looks quieter than it is. " +
    (stats.pedestrian_volume == null
      ? "No counter on this loop."
      : `${measured}% of the loop is near a counter` +
        (peak != null ? `; busiest stretch ${peak.toLocaleString()} / day.` : "."));
  if (stats.pedestrian_volume == null) return { value: "—", label: "No count", hint };
  const n = stats.pedestrian_volume < 1 ? "<1" : stats.pedestrian_volume.toLocaleString();
  return { value: n, label: "walkers / day", hint };
}

export default function ControlPanel({
  distanceKm,
  shade,
  trail,
  crowd,
  onDistanceChange,
  onShadeChange,
  onTrailChange,
  onCrowdChange,
  loading,
  error,
  stats,
}: Props) {
  // Free text while the field is focused; committed (clamped, snapped to 0.5)
  // on blur/Enter so partial input like "1" or "090" never reaches the API.
  const [draft, setDraft] = useState<string | null>(null);
  const commitDraft = () => {
    if (draft !== null) {
      const v = Number(draft);
      onDistanceChange(Number.isFinite(v) && draft.trim() !== "" ? clampKm(v) : distanceKm);
      setDraft(null);
    }
  };

  return (
    <aside className="card" aria-label="Route controls">
      <header className="card-header">
        <div className="card-icon" aria-hidden="true">
          <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
            <path d="M11 20A7 7 0 0 1 9.8 6.1C15.5 5 17 4.48 19 2c1 2 2 4.18 2 8 0 5.5-4.78 10-10 10Z" />
            <path d="M2 21c0-3 1.85-5.36 5.08-6" />
          </svg>
        </div>
        <div>
          <h1 className="card-title">Micro-Climate Navigator</h1>
          <p className="card-subtitle">Shaded loops · Kitchener–Waterloo</p>
        </div>
      </header>

      <div className="section-label">Route</div>
      <div className="group">
        <div className="cell cell-row">
          <label className="cell-label" htmlFor="distance">
            Distance
          </label>
          <div className="stepper" role="group" aria-label="Distance in kilometres">
            <button
              type="button"
              aria-label="Decrease distance"
              disabled={distanceKm <= MIN_KM}
              onClick={() => onDistanceChange(clampKm(distanceKm - STEP_KM))}
            >
              −
            </button>
            <input
              id="distance"
              type="number"
              inputMode="decimal"
              min={MIN_KM}
              max={MAX_KM}
              step={STEP_KM}
              value={draft ?? distanceKm}
              onChange={(e) => {
                const raw = e.target.value;
                setDraft(raw);
                const v = Number(raw);
                if (raw !== "" && Number.isFinite(v) && v >= MIN_KM && v <= MAX_KM) {
                  onDistanceChange(clampKm(v));
                }
              }}
              onBlur={commitDraft}
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  commitDraft();
                  (e.target as HTMLInputElement).blur();
                }
              }}
            />
            <button
              type="button"
              aria-label="Increase distance"
              disabled={distanceKm >= MAX_KM}
              onClick={() => onDistanceChange(clampKm(distanceKm + STEP_KM))}
            >
              +
            </button>
          </div>
        </div>
      </div>

      <div className="section-label">Preferences</div>
      <div className="group">
        <Slider id="shade" label="Maximize Shade" value={shade} onChange={onShadeChange} accent="var(--green)" />
        <Slider id="trail" label="Maximize Trails" value={trail} onChange={onTrailChange} accent="var(--teal)" />
        <Slider id="crowd" label="Avoid Crowds" value={crowd} onChange={onCrowdChange} accent="var(--orange)" />
      </div>

      {(loading || error || stats) && (
        <>
          <div className="section-label">Your loop</div>
          <div className="group">
            {loading && (
              <div className="status" role="status">
                <span className="spinner" aria-hidden="true" />
                Finding a loop…
              </div>
            )}
            {!loading && error && (
              <div className="status error" role="alert">
                {error}
              </div>
            )}
            {!loading && !error && stats && (
              <>
                <div className="hero">
                  <span className="hero-value">{(stats.distance_m / 1000).toFixed(2)}</span>
                  <span className="hero-unit">km</span>
                  <span className="hero-caption">
                    target {(stats.target_distance_m / 1000).toFixed(1)} km
                  </span>
                </div>
                <div className="stat-grid">
                  <Stat
                    value={pct(stats.canopy_pct)}
                    label="Under canopy"
                    hint="Share of the path corridor covered by tree canopy (Kitchener 2019 LiDAR; street-tree inventories and woodland polygons elsewhere)."
                    accent="var(--green)"
                  />
                  <Stat
                    value={pct(stats.trail_fraction)}
                    label="On a trail"
                    hint="Share of the loop on a path or multi-use trail (not the street beside it), measured against City and Region trail centrelines."
                    accent="var(--teal)"
                  />
                  <Stat {...crowdStat(stats)} accent="var(--orange)" />
                  <Stat {...waterStat(stats)} accent="var(--blue)" />
                  <Stat
                    value={pct(stats.priority_trail_fraction)}
                    label="Major trail"
                    hint="Share on Waterloo’s Major Active Transportation Routes (Iron Horse, Laurel, Spurline, and similar)."
                    accent="var(--teal)"
                  />
                  <Stat
                    value={pct(stats.winter_maintained_fraction)}
                    label="Cleared in winter"
                    hint="Share on Waterloo pathways the City marks as winter-maintained (plowed or packed). Kitchener trails do not publish this flag, so they count as not cleared."
                    accent="var(--text-3)"
                  />
                </div>
              </>
            )}
          </div>
        </>
      )}
    </aside>
  );
}
