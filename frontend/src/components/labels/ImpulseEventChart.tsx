import { priceDecimals, stepPath, ticks } from '@/components/labels/labelModel'
import { useWidth } from '@/components/labels/useWidth'
import type { ImpulseEventDetail } from '@/types/labels'
import { fmtTime } from '@/utils/format'

const H = 280
const M = { left: 62, right: 84, top: 22, bottom: 24 }

/** One candidate movement in detail: the price before it (what the model can see), the
 *  last input time T, and everything after T (used only to decide the label). */
export function ImpulseEventChart({ detail }: { detail: ImpulseEventDetail }) {
  const [ref, width] = useWidth()
  const e = detail.event
  const span = detail.end_ms - detail.start_ms
  const inner = width - M.left - M.right
  const x = (t: number) => M.left + ((t - detail.start_ms) / span) * inner
  const side = e.direction > 0 ? 'up' : 'down'
  const lv = detail.levels
  const moved = e.outcome === 'movement'
  const prices = [...detail.path.map((p) => p[1]), lv.origin, lv.onset, lv.sharp, ...(moved ? [lv.confirm] : [])]
  const min = Math.min(...prices)
  const max = Math.max(...prices)
  const pad = (max - min || 1) * 0.1
  const y = (v: number) => M.top + (1 - (v - min + pad) / (max - min + 2 * pad)) * (H - M.top - M.bottom)
  const d = priceDecimals(max)
  const lastInput = detail.decisions.length ? Math.min(...detail.decisions.map((r) => r.ts_ms)) : null
  const before = lastInput == null ? [] : detail.path.filter((p) => p[0] <= lastInput)
  const after = lastInput == null ? detail.path : detail.path.filter((p) => p[0] >= lastInput)
  if (lastInput != null && before.length && after[0]?.[0] !== lastInput) after.unshift([lastInput, before[before.length - 1]![1]])
  const levels: [string, number, string][] = [
    ['origin', lv.origin, 'lbl-cross'], ['onset', lv.onset, `lbl-barrier ${side} faint`],
    ['sharp', lv.sharp, `lbl-barrier ${side}`],
    ...(moved ? [['significant', lv.confirm, `lbl-barrier ${side}`] as [string, number, string]] : []),
    ['strong', lv.strong, `lbl-barrier ${side} dotted`],
  ]
  const marks: [string, number][] = [['start', e.movement_start_ts], ['onset', e.onset_ts], ['sharp', e.sharp_ts], ...(moved ? ([['confirmed', e.confirmation_ts], ['peak', e.peak_ts]] as [string, number][]) : []), ['end', e.end_ts]]
  const inView = (t: number) => t >= detail.start_ms && t <= detail.end_ms
  const px = (v: number) => (e.direction > 0 ? 1 : -1) * ((v - lv.origin) / lv.origin) * 1e4

  return (
    <div ref={ref} className="lbl-chart">
      <svg width={width} height={H} role="img" aria-label={moved ? `${e.label_name} confirmed movement: price, sharp move, continuation and peak` : `${e.label_name} false-breakout candidate: price and failed continuation`}>
        {lastInput != null && <rect className="lbl-zone-input" x={M.left} y={M.top} width={Math.max(0, x(lastInput) - M.left)} height={H - M.top - M.bottom} />}
        {lastInput != null && <rect className="lbl-zone-future" x={x(lastInput)} y={M.top} width={Math.max(0, width - M.right - x(lastInput))} height={H - M.top - M.bottom} />}
        {ticks(min, max, 4).map((p) => (
          <g key={p}>
            <line className="lbl-grid" x1={M.left} x2={width - M.right} y1={y(p)} y2={y(p)} />
            <text className="lbl-axis" x={M.left - 6} y={y(p) + 4} textAnchor="end">{p.toFixed(d)}</text>
          </g>
        ))}
        {levels.map(([name, v, cls]) => (
          <g key={name}>
            <line className={cls} x1={M.left} x2={width - M.right} y1={y(v)} y2={y(v)} />
            <text className="lbl-barrier-text" x={width - M.right + 4} y={y(v) + 4}>{name} {name === 'origin' ? '' : `${px(v) >= 0 ? '+' : ''}${px(v).toFixed(1)}`}</text>
          </g>
        ))}
        {before.length > 0 && <path className="lbl-price" d={stepPath(before.map((p) => [p[0], p[1]]), x, y)} />}
        <path className="lbl-price future" d={stepPath(after.map((p) => [p[0], p[1]]), x, y)} />
        {marks.filter(([, t]) => inView(t)).map(([name, t]) => (
          <g key={name}>
            <line className="lbl-end" x1={x(t)} x2={x(t)} y1={M.top} y2={H - M.bottom} />
            <text className="lbl-axis" x={x(t)} y={M.top - 6} textAnchor="middle">{name}</text>
          </g>
        ))}
        {lastInput != null && inView(lastInput) && (
          <g>
            <line className="lbl-now" x1={x(lastInput)} x2={x(lastInput)} y1={M.top} y2={H - M.bottom} />
            <text className="lbl-axis" x={x(lastInput)} y={H - 8} textAnchor="end">last input T</text>
          </g>
        )}
        {detail.decisions.filter((r) => r.decision_mid != null && inView(r.ts_ms)).map((r) => (
          <circle key={r.ts_ms} className="lbl-dot" cx={x(r.ts_ms)} cy={y(r.decision_mid!)} r={4}>
            <title>{`Decision ${fmtTime(r.ts_ms)}.${String(r.ts_ms % 1000).padStart(3, '0')} · ${r.label_name}${r.lead_ms != null ? ` · ${r.lead_ms} ms before the start` : ''}`}</title>
          </circle>
        ))}
        <circle className={`lbl-impulse ${side}`} cx={x(e.movement_start_ts)} cy={y(e.movement_start_ts === e.onset_ts && e.origin_ts !== e.onset_ts ? e.onset_price : e.origin_price)} r={5} />
        <circle className={`imp-sharp ${side}`} cx={x(e.sharp_ts)} cy={y(e.sharp_price)} r={4.5} />
        {moved && <path className={`imp-confirm ${side}`} d={`M${x(e.confirmation_ts)},${y(e.confirm_price) - 6}l6,6l-6,6l-6,-6z`} />}
        {moved && <rect className="imp-peak" x={x(e.peak_ts) - 3.5} y={y(e.peak_price) - 3.5} width={7} height={7} />}
        {[0, 0.5, 1].map((f) => (
          <text key={f} className="lbl-axis" x={M.left + f * inner} y={H - 8} textAnchor={f === 0 ? 'start' : f === 1 ? 'end' : 'middle'}>
            {f === 0.5 && lastInput != null ? '' : fmtTime(detail.start_ms + f * span)}
          </text>
        ))}
      </svg>
    </div>
  )
}
