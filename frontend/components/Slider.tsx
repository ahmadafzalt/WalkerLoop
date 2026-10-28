"use client";

import type { CSSProperties } from "react";

interface Props {
  id: string;
  label: string;
  value: number;
  onChange: (v: number) => void;
  /** Solid accent colour for the filled track (CSS colour). */
  accent: string;
  min?: number;
  max?: number;
  step?: number;
  format?: (v: number) => string;
}

const percent = (v: number) => `${Math.round(v * 100)}%`;

export default function Slider({
  id,
  label,
  value,
  onChange,
  accent,
  min = 0,
  max = 1,
  step = 0.05,
  format = percent,
}: Props) {
  const fill = ((value - min) / (max - min)) * 100;
  return (
    <div className="cell" style={{ "--accent": accent } as CSSProperties}>
      <div className="cell-row">
        <label className="cell-label" htmlFor={id}>
          {label}
        </label>
        <span className="cell-value">{format(value)}</span>
      </div>
      <div className="slider">
        <div className="slider-track" />
        <div className="slider-fill" style={{ width: `${fill}%` }} />
        <input
          id={id}
          type="range"
          min={min}
          max={max}
          step={step}
          value={value}
          onChange={(e) => onChange(Number(e.target.value))}
          aria-valuetext={format(value)}
        />
      </div>
    </div>
  );
}
