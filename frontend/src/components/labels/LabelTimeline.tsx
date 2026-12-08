import { useState, type PointerEvent } from 'react'
import { priceDecimals, stepPath, ticks } from '@/components/labels/labelModel'
import { useWidth } from '@/components/labels/useWidth'
import type { Timeline } from '@/types/labels'
import { fmtTime } from '@/utils/format'

const PRICE_H = 150
const STRIP_H = 56
const M = { left: 62, right: 12, top: 8, gap: 10, bottom: 22 }
const STACK = [['UP', 'up'], ['NEUTRAL', 'neutral'], ['DOWN', 'down'], ['UNLABELLED', 'none']] as const

export function LabelTimeline({ data, selected, onPick }: { data: Timeline; selected: number | null; onPick: (ts: number) => void }) {
  const [ref, width] = useWidth()
  const [hover, setHover] = useState<number | null>(null)
  const inner = width - M.left - M.right
  const x = (t: number) => M.left + ((t - data.start_ms) / (data.end_ms - data.start_ms)) * inner
  const mids = data.path.map((p) => p[1])
  const min = mids.length ? Math.min(...mids) : 0
  const max = mids.length ? Math.max(...mids) : 1
  const pad = (max - min || 1) * 0.08
  const y = (v: number) => M.top + (1 - (v - min + pad) / (max - min + 2 * pad)) * PRICE_H
  const stripTop = M.top + PRICE_H + M.gap
  const height = stripTop + STRIP_H + M.bottom
  const segments = new Map<number, [number, number][]>()
  for (const [t, mid, s] of data.path) {
    if (!segments.has(s)) segments.set(s, [])
    segments.get(s)!.push([t, mid])
  }
  const n = data.counts.UP.length
  const timeAt = (e: PointerEvent<SVGSVGElement>) => {
    const px = e.clientX - e.currentTarget.getBoundingClientRect().left
    const t = data.start_ms + ((px - M.left) / inner) * (data.end_ms - data.start_ms)
    return t >= data.start_ms && t < data.end_ms ? Math.round(t) : null
  }
  const bucket = hover == null ? null : Math.min(n - 1, Math.floor((hover - data.start_ms) / data.bucket_ms))
  const readout = bucket == null
    ? 'Tap or click anywhere to open the decision at that moment.'
    : `${fmtTime(data.start_ms + bucket * data.bucket_ms)} · ${STACK.map(([k]) => `${k.toLowerCase()} ${data.counts[k][bucket] ?? 0}`).join(' · ')}`
  const d = priceDecimals(max)
  const most = Math.max(1, ...Array.from({ length: n }, (_, i) => STACK.reduce((a, [k]) => a + (data.counts[k][i] ?? 0), 0)))

  return (
    <div ref={ref} className="lbl-chart">
      <svg width={width} height={height} role="img" aria-label="Mid price and number of decisions per label over time" className="lbl-click"
        onPointerMove={(e) => setHover(timeAt(e))} onPointerLeave={() => setHover(null)}
        onClick={(e) => { const t = timeAt(e as unknown as PointerEvent<SVGSVGElement>); if (t != null) onPick(t) }}>
        <defs>
          <pattern id="lbl-hatch" width="5" height="5" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
            <line x1="0" y1="0" x2="0" y2="5" className="lbl-hatch" />
          </pattern>
        </defs>
        {mids.length > 0 && ticks(min, max, 3).map((p) => (
          <g key={p}>
            <line className="lbl-grid" x1={M.left} x2={width - M.right} y1={y(p)} y2={y(p)} />
            <text className="lbl-axis" x={M.left - 6} y={y(p) + 4} textAnchor="end">{p.toFixed(d)}</text>
          </g>
        ))}
        {[...segments].map(([s, pts]) => <path key={s} className="lbl-price future" d={stepPath(pts, x, y)} />)}
        {(data.impulses ?? []).filter((m) => m.ts_ms >= data.start_ms && m.ts_ms < data.end_ms).map((m) => (
          <circle key={`${m.direction}${m.ts_ms}`} className={`lbl-impulse ${m.direction === 'UP' ? 'up' : 'down'}`}
            cx={x(m.ts_ms)} cy={y(m.price)} r={4} pointerEvents="none">
            <title>{`${m.direction} impulse start · ${fmtTime(m.ts_ms)}.${String(m.ts_ms % 1000).padStart(3, '0')} · ${m.price.toFixed(d)}`}</title>
          </circle>
        ))}
        <text className="lbl-axis" x={M.left - 6} y={stripTop + STRIP_H / 2 + 4} textAnchor="end">labels</text>
        {Array.from({ length: n }, (_, i) => {
          const total = STACK.reduce((a, [k]) => a + (data.counts[k][i] ?? 0), 0)
          if (!total) return null
          const left = x(data.start_ms + i * data.bucket_ms)
          const w = Math.max(1, x(data.start_ms + Math.min((i + 1) * data.bucket_ms, data.end_ms - data.start_ms)) - left)
          let at = stripTop
          return STACK.map(([k, cls]) => {
            const h = ((data.counts[k][i] ?? 0) / most) * STRIP_H
            if (!h) return null
            const rect = <rect key={`${i}${k}`} className={`lbl-fill ${cls}`} x={left} y={at} width={w + 0.3} height={h} />
            at += h
            return rect
          })
        })}
        {(width < 520 ? [0, 0.5, 1] : [0, 0.25, 0.5, 0.75, 1]).map((f) => (
          <text key={f} className="lbl-axis" x={M.left + f * inner} y={height - 7} textAnchor={f === 0 ? 'start' : f === 1 ? 'end' : 'middle'}>
            {fmtTime(data.start_ms + f * (data.end_ms - data.start_ms))}
          </text>
        ))}
        {selected != null && selected >= data.start_ms && selected <= data.end_ms && (
          <line className="lbl-now" x1={x(selected)} x2={x(selected)} y1={M.top} y2={stripTop + STRIP_H} />
        )}
        {hover != null && <line className="lbl-cross" x1={x(hover)} x2={x(hover)} y1={M.top} y2={stripTop + STRIP_H} />}
      </svg>
      <p className="lbl-readout">{readout}</p>
    </div>
  )
}
