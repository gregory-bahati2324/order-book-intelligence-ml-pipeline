import { useState, type PointerEvent } from 'react'
import { leg } from '@/components/labels/impulseModel'
import { priceDecimals, secs, stepPath, ticks } from '@/components/labels/labelModel'
import { useWidth } from '@/components/labels/useWidth'
import type { ImpulseEvent, ImpulseTimeline as Data } from '@/types/labels'
import { fmtTime } from '@/utils/format'

const PRICE_H = 170
const LANE_H = 12
const STRIP_H = 40
const M = { left: 62, right: 12, top: 8, gap: 8, bottom: 22 }
const STACK = [['UP', 'up'], ['NEUTRAL', 'neutral'], ['DOWN', 'down']] as const

const side = (e: ImpulseEvent) => (e.direction > 0 ? 'up' : 'down')

function Lane({ label, events, y, x, start, end }: { label: string; events: ImpulseEvent[]; y: number; x: (t: number) => number; start: number; end: number }) {
  return (
    <g>
      <text className="lbl-axis" x={M.left - 6} y={y + LANE_H - 2} textAnchor="end">{label}</text>
      {events.filter((e) => e.movement_start_ts < end && e.peak_ts >= start).map((e) => {
        const left = x(Math.max(start, e.movement_start_ts))
        const w = Math.max(2, x(Math.min(end, Math.max(e.peak_ts, e.confirmation_ts))) - left)
        const cls = e.outcome === 'movement'
          ? `${side(e)} ${e.strength_name}`
          : e.outcome === 'false_breakout' ? `false-breakout ${side(e)}` : 'rej'
        return <rect key={e.event_id} className={`imp-bar ${cls}`} x={left} y={y} width={w} height={LANE_H - 2} rx={2} />
      })}
    </g>
  )
}

/** Price line with, for every movement: its start (filled dot in the UP / DOWN colour), the end
 *  of the sharp move (ring), where it was confirmed (diamond), the peak (small square) and the
 *  movement itself (thick line). */
export function ImpulseTimeline({ data, compare, selected, showRejected, onPick }: {
  data: Data
  /** Movements found with another parameter set, drawn as a second lane. */
  compare: ImpulseEvent[] | null
  selected: number | null
  showRejected: boolean
  onPick: (ts: number) => void
}) {
  const [ref, width] = useWidth()
  const [hover, setHover] = useState<number | null>(null)
  const inner = width - M.left - M.right
  const span = data.end_ms - data.start_ms
  const x = (t: number) => M.left + ((t - data.start_ms) / span) * inner
  const mids = data.path.map((p) => p[1])
  const min = mids.length ? Math.min(...mids) : 0
  const max = mids.length ? Math.max(...mids) : 1
  const pad = (max - min || 1) * 0.08
  const y = (v: number) => M.top + (1 - (v - min + pad) / (max - min + 2 * pad)) * PRICE_H
  const lanes = compare ? 2 : 1
  const laneTop = M.top + PRICE_H + M.gap
  const stripTop = laneTop + lanes * LANE_H + M.gap
  const height = stripTop + STRIP_H + M.bottom
  const segments = new Map<number, [number, number][]>()
  for (const [t, mid, s] of data.path) {
    if (!segments.has(s)) segments.set(s, [])
    segments.get(s)!.push([t, mid])
  }
  const shown = data.events.filter((e) => e.outcome === 'movement' || showRejected)
  const timeAt = (e: PointerEvent<SVGSVGElement>) => {
    const px = e.clientX - e.currentTarget.getBoundingClientRect().left
    const t = data.start_ms + ((px - M.left) / inner) * span
    return t >= data.start_ms && t < data.end_ms ? Math.round(t) : null
  }
  const n = data.counts.UP.length
  const under = hover == null ? undefined : shown.find((e) => hover >= e.movement_start_ts && hover <= Math.max(e.peak_ts, e.confirmation_ts))
  const bucket = hover == null ? null : Math.min(n - 1, Math.floor((hover - data.start_ms) / data.bucket_ms))
  const readout = hover == null
    ? 'Tap or click a candidate to open its details.'
    : under
      ? `${under.outcome === 'movement' ? `${under.label_name} confirmed movement (${under.strength_name})` : under.outcome === 'false_breakout' ? `${under.label_name} directional training candidate · false breakout` : under.outcome.replaceAll('_', ' ')} · ${fmtTime(under.movement_start_ts)} · sharp in ${secs(under.sharp_ts - under.origin_ts)}${under.outcome === 'movement' ? ` · continued · peak ${under.peak_bps.toFixed(2)} bps` : ''}`
      : `${fmtTime(hover)} · ${STACK.map(([k]) => `${k.toLowerCase()} ${data.counts[k][bucket ?? 0] ?? 0}`).join(' · ')} decisions`
  const d = priceDecimals(max)
  const most = Math.max(1, ...Array.from({ length: n }, (_, i) => STACK.reduce((a, [k]) => a + (data.counts[k][i] ?? 0), 0)))
  const startPrice = (e: ImpulseEvent) => (e.movement_start_ts === e.onset_ts && e.movement_start_ts !== e.origin_ts ? e.onset_price : e.origin_price)

  return (
    <div ref={ref} className="lbl-chart">
      <svg width={width} height={height} role="img" aria-label="Mid price with confirmed movements and directional false-breakout candidates" className="lbl-click"
        onPointerMove={(e) => setHover(timeAt(e))} onPointerLeave={() => setHover(null)}
        onClick={(e) => { const t = timeAt(e as unknown as PointerEvent<SVGSVGElement>); if (t != null) onPick(t) }}>
        {mids.length > 0 && ticks(min, max, 3).map((p) => (
          <g key={p}>
            <line className="lbl-grid" x1={M.left} x2={width - M.right} y1={y(p)} y2={y(p)} />
            <text className="lbl-axis" x={M.left - 6} y={y(p) + 4} textAnchor="end">{p.toFixed(d)}</text>
          </g>
        ))}
        {[...segments].map(([s, pts]) => <path key={s} className="lbl-price future" d={stepPath(pts, x, y)} />)}
        {shown.map((e) => {
          if (e.outcome !== 'movement') {
            return (
              <circle key={e.event_id} className={`imp-rej ${e.outcome === 'false_breakout' ? `false-breakout ${side(e)}` : ''}`} cx={x(e.movement_start_ts)} cy={y(startPrice(e))} r={5} pointerEvents="none">
                <title>{`${e.outcome === 'false_breakout' ? `${e.label_name} directional training candidate` : `${e.label_name} candidate`}: ${e.outcome.replaceAll('_', ' ')} · ${fmtTime(e.movement_start_ts)}`}</title>
              </circle>
            )
          }
          const pts = leg(data.path.filter((p) => p[2] === e.segment_id), e)
          return (
            <g key={e.event_id} pointerEvents="none">
              {pts.length > 1 && <path className={`imp-leg ${side(e)} ${e.strength_name}`} d={stepPath(pts, x, y)} />}
              <circle className={`lbl-impulse ${side(e)}`} cx={x(e.movement_start_ts)} cy={y(startPrice(e))} r={4}>
                <title>{`${e.label_name} movement start · ${fmtTime(e.movement_start_ts)}.${String(e.movement_start_ts % 1000).padStart(3, '0')} · ${e.origin_price.toFixed(d)}`}</title>
              </circle>
              <circle className={`imp-sharp ${side(e)}`} cx={x(e.sharp_ts)} cy={y(e.sharp_price)} r={3.5}>
                <title>{`Sharp: ${e.sharp_bps.toFixed(2)} bps within ${secs(e.sharp_ts - e.origin_ts)}`}</title>
              </circle>
              <path className={`imp-confirm ${side(e)}`} d={`M${x(e.confirmation_ts)},${y(e.confirm_price) - 5}l5,5l-5,5l-5,-5z`}>
                <title>{`Continued to ${e.confirm_bps.toFixed(2)} bps, ${secs(e.time_to_confirm_ms)} after the start`}</title>
              </path>
              <rect className="imp-peak" x={x(e.peak_ts) - 3} y={y(e.peak_price) - 3} width={6} height={6}>
                <title>{`Peak ${e.peak_bps.toFixed(2)} bps (${e.strength_name})`}</title>
              </rect>
            </g>
          )
        })}
        <Lane label={compare ? 'A' : 'moves'} events={shown} y={laneTop} x={x} start={data.start_ms} end={data.end_ms} />
        {compare && <Lane label="B" events={compare.filter((e) => e.outcome === 'movement' || showRejected)} y={laneTop + LANE_H} x={x} start={data.start_ms} end={data.end_ms} />}
        <text className="lbl-axis" x={M.left - 6} y={stripTop + STRIP_H / 2 + 4} textAnchor="end">decisions</text>
        {Array.from({ length: n }, (_, i) => {
          const total = STACK.reduce((a, [k]) => a + (data.counts[k][i] ?? 0), 0)
          if (!total) return null
          const left = x(data.start_ms + i * data.bucket_ms)
          const w = Math.max(1, x(data.start_ms + Math.min((i + 1) * data.bucket_ms, span)) - left)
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
            {fmtTime(data.start_ms + f * span)}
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
