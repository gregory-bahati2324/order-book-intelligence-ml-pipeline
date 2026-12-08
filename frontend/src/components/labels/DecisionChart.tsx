import { useState, type PointerEvent } from 'react'
import { priceDecimals, secs, stepPath, ticks, verdict } from '@/components/labels/labelModel'
import { useWidth } from '@/components/labels/useWidth'
import type { Detail, LabelConfig, LabelRow } from '@/types/labels'

/** Default dataset input window (100 steps of 100 ms). A dataset build may choose another. */
export const INPUT_WINDOW_MS = 10_000
const H = 320
const M = { top: 34, right: 12, bottom: 28, left: 62 }

export function DecisionChart({ detail, row, cfg }: { detail: Detail; row: LabelRow; cfg: LabelConfig }) {
  const [ref, width] = useWidth()
  const narrow = width < 520
  const [hover, setHover] = useState<number | null>(null)
  const T = detail.ts_ms
  const t0 = T - detail.context_ms
  const horizonEnd = T + row.horizon_ms
  const t1 = horizonEnd + Math.max(1000, row.horizon_ms * 0.25)
  const visible = detail.path.filter(([t]) => t <= t1)
  const before = visible.filter(([t]) => t < t0).at(-1)
  const shown: [number, number][] = [...(before ? [[t0, before[1]] as [number, number]] : []), ...visible.filter(([t]) => t >= t0)]
  const past = shown.filter(([t]) => t <= T)
  const last = past.at(-1)
  const future = last ? ([[T, last[1]], ...shown.filter(([t]) => t > T)] as [number, number][]) : []

  const values = shown.map((p) => p[1])
  for (const v of [row.upper_barrier, row.lower_barrier]) if (v != null) values.push(v)
  if (!values.length) return <p className="lbl-note">No price points around this decision.</p>
  const min = Math.min(...values)
  const max = Math.max(...values)
  const pad = (max - min || max * 1e-4) * 0.12
  const lo = min - pad
  const hi = max + pad
  const x = (t: number) => M.left + ((t - t0) / (t1 - t0)) * (width - M.left - M.right)
  const y = (v: number) => M.top + (1 - (v - lo) / (hi - lo)) * (H - M.top - M.bottom)
  const d = priceDecimals(max)
  const bottom = H - M.bottom
  const v = verdict(row)
  const crossing = v === 'UP' ? { t: row.first_upper_cross_ms, glyph: '▲', cls: 'up' }
    : v === 'DOWN' ? { t: row.first_lower_cross_ms, glyph: '▼', cls: 'down' } : null
  const priceAt = (t: number) => shown.filter(([pt]) => pt <= t).at(-1)?.[1]
  const move = (e: PointerEvent<SVGSVGElement>) => {
    const px = e.clientX - e.currentTarget.getBoundingClientRect().left
    const t = t0 + ((px - M.left) / (width - M.left - M.right)) * (t1 - t0)
    setHover(t >= t0 && t <= (shown.at(-1)?.[0] ?? t0) + 100 ? t : null)
  }
  const hv = hover == null ? undefined : priceAt(hover)
  const inputStart = Math.max(t0, T - INPUT_WINDOW_MS)
  const xStep = Math.max(1, Math.ceil((t1 - t0) / 1000 / Math.max(3, width / 70)))
  const stepS = [1, 2, 5, 10, 15, 30, 60].find((s) => s >= xStep) ?? 60
  const xTicks: number[] = []
  for (let s = -Math.floor(detail.context_ms / 1000 / stepS) * stepS; T + s * 1000 <= t1; s += stepS) xTicks.push(s)

  return (
    <div ref={ref} className="lbl-chart">
      <svg width={width} height={H} role="img" aria-label={`Mid price around the decision, with its ${secs(row.horizon_ms)} barriers`}
        onPointerMove={move} onPointerDown={move} onPointerLeave={() => setHover(null)}>
        <rect className="lbl-zone-input" x={x(inputStart)} y={M.top} width={x(T) - x(inputStart)} height={bottom - M.top} />
        <rect className="lbl-zone-future" x={x(T)} y={M.top} width={x(horizonEnd) - x(T)} height={bottom - M.top} />
        {ticks(lo, hi, 5).map((p) => (
          <g key={p}>
            <line className="lbl-grid" x1={M.left} x2={width - M.right} y1={y(p)} y2={y(p)} />
            <text className="lbl-axis" x={M.left - 6} y={y(p) + 4} textAnchor="end">{p.toFixed(d)}</text>
          </g>
        ))}
        {xTicks.map((s) => (
          <text key={s} className="lbl-axis" x={x(T + s * 1000)} y={H - 10} textAnchor="middle">{s === 0 ? 'T' : `${s > 0 ? '+' : '−'}${Math.abs(s)}s`}</text>
        ))}
        <text className="lbl-axis" x={x(T) - 6} y={14} textAnchor="end">{narrow ? 'past' : 'past: may be model input'}</text>
        <text className="lbl-axis" x={x(T) + 6} y={14}>{narrow ? 'future' : 'future: label only'}</text>
        <line className="lbl-now" x1={x(T)} x2={x(T)} y1={20} y2={bottom} />
        <line className="lbl-end" x1={x(horizonEnd)} x2={x(horizonEnd)} y1={M.top} y2={bottom} />
        {([['up', row.upper_barrier, row.up_barrier_bps, '+'], ['down', row.lower_barrier, row.down_barrier_bps, '−']] as const).map(([cls, level, size, sign]) =>
          level == null ? null : (
            <g key={cls}>
              <line className={`lbl-barrier ${cls}`} x1={x(T)} x2={x(horizonEnd)} y1={y(level)} y2={y(level)} />
              <text className="lbl-barrier-text" x={x(T) - 6} y={y(level) + (cls === 'up' ? -5 : 13)} textAnchor="end">
                {cls === 'up' ? '▲' : '▼'} {narrow ? `${sign}${size?.toFixed(2)} bps` : `${level.toFixed(d)} (${sign}${size?.toFixed(2)} bps)`}
              </text>
            </g>
          ))}
        <path className="lbl-price" d={stepPath(past, x, y)} />
        <path className="lbl-price future" d={stepPath(future, x, y)} />
        {last && <circle className="lbl-dot" cx={x(T)} cy={y(last[1])} r={4.5} />}
        {crossing?.t != null && priceAt(crossing.t) != null && (
          <g>
            <circle className={`lbl-hit ${crossing.cls}`} cx={x(crossing.t)} cy={y(priceAt(crossing.t)!)} r={6} />
            <text className="lbl-barrier-text" x={x(crossing.t)} y={y(priceAt(crossing.t)!) + (v === 'UP' ? -11 : 19)} textAnchor={x(crossing.t) > width - 45 ? 'end' : 'middle'}>{crossing.glyph} first touch</text>
          </g>
        )}
        {hover != null && hv != null && last && (
          <g pointerEvents="none">
            <line className="lbl-cross" x1={x(hover)} x2={x(hover)} y1={M.top} y2={bottom} />
            <circle className="lbl-dot" cx={x(hover)} cy={y(hv)} r={3.5} />
          </g>
        )}
      </svg>
      <p className="lbl-readout" aria-live="off">
        {hover != null && hv != null && last
          ? `T ${hover >= T ? '+' : '−'}${(Math.abs(hover - T) / 1000).toFixed(1)} s · mid ${hv.toFixed(d)} · ${((hv / (row.decision_mid ?? last[1]) - 1) * 1e4).toFixed(2)} bps from decision price`
          : 'Touch or hover the chart to read prices.'}
      </p>
      <ul className="lbl-legend">
        <li><i className="sw zone-input" />last {secs(INPUT_WINDOW_MS)} (default model input window)</li>
        <li><i className="sw zone-future" />the {secs(row.horizon_ms)} horizon</li>
        <li><i className="sw line-up" />upper barrier</li>
        <li><i className="sw line-down" />lower barrier</li>
      </ul>
      {detail.context_ms >= cfg.vol_lookback_ms && <p className="lbl-note">The whole chart left of T is the {secs(cfg.vol_lookback_ms)} used to measure volatility.</p>}
    </div>
  )
}
