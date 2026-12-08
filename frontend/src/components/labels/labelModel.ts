/** Pure presentation logic: turns a stored label row into words. It never relabels. */
import type { LabelConfig, LabelRow } from '@/types/labels'

export const secs = (ms: number) => `${+(ms / 1000).toFixed(1)} s`
const bps = (v: number | null | undefined) => (v == null ? '—' : `${v.toFixed(2)} bps`)
const price = (v: number | null | undefined, d: number) => (v == null ? '—' : v.toFixed(d))

export function priceDecimals(mid: number): number {
  return mid >= 1000 ? 2 : mid >= 10 ? 3 : 5
}

export interface Barrier {
  bps: number
  /** which of the three terms set the barrier */
  setBy: 'volatility' | 'minimum move' | 'trading cost'
  volatility: number
  minimum: number
  cost: number | null
}

/** Re-derives the three candidate terms of one barrier for explanation only. */
export function barrierTerms(
  cfg: LabelConfig, sigma: number, multiplier: number, stored: number, spreadBps: number | null,
): Barrier {
  const volatility = multiplier * sigma
  const cost = cfg.cost_multiple === 0 ? 0 : spreadBps == null ? null : cfg.cost_multiple * (cfg.round_trip_fee_bps + spreadBps)
  const close = (a: number) => Math.abs(a - stored) <= 1e-6 * Math.max(1, stored)
  const setBy = close(volatility) ? 'volatility' : close(cfg.min_move_bps) ? 'minimum move' : 'trading cost'
  return { bps: stored, setBy, volatility, minimum: cfg.min_move_bps, cost }
}

export type Verdict = 'UP' | 'DOWN' | 'NEUTRAL' | 'NONE'

export function verdict(row: LabelRow): Verdict {
  if (row.status_name !== 'ok') return 'NONE'
  return row.label === 2 ? 'UP' : row.label === 0 ? 'DOWN' : 'NEUTRAL'
}

export const GLYPH: Record<Verdict, string> = { UP: '▲', DOWN: '▼', NEUTRAL: '●', NONE: '✕' }

export interface Explanation {
  headline: string
  steps: string[]
  /** how the barrier compares with what a round trip would cost; null if it cannot be told */
  costNote: string | null
}

export function explain(row: LabelRow, cfg: LabelConfig, spreadBps: number | null): Explanation {
  const H = secs(row.horizon_ms)
  if (row.status_name === 'incomplete_future_horizon') {
    return {
      headline: `No label: the data does not cover the next ${H}`,
      steps: ['The capture ended, or a gap started, before the horizon finished. The outcome is unknown, so it is not guessed and not called NEUTRAL.'],
      costNote: null,
    }
  }
  if (row.status_name === 'insufficient_volatility_history') {
    return {
      headline: 'No label: not enough past data to size the barriers',
      steps: [`The barriers need ${secs(cfg.vol_lookback_ms)} of uninterrupted history before the decision.`],
      costNote: null,
    }
  }
  const d = priceDecimals(row.decision_mid ?? 0)
  const upper = row.up_barrier_bps
  const lower = row.down_barrier_bps
  if (row.sigma_bps == null || upper == null || lower == null) {
    return { headline: 'No label: values are missing for this decision', steps: [], costNote: null }
  }
  const up = barrierTerms(cfg, row.sigma_bps, cfg.up_multiplier, upper, spreadBps)
  const down = barrierTerms(cfg, row.sigma_bps, cfg.down_multiplier, lower, spreadBps)
  const term = (m: number, b: Barrier) =>
    `max(${m} × ${row.sigma_bps!.toFixed(2)} = ${b.volatility.toFixed(2)}, minimum ${b.minimum.toFixed(2)}, cost floor ${
      cfg.cost_multiple === 0 ? 'off' : bps(b.cost)
    }) = ${bps(b.bps)}, set by ${b.setBy}`
  const steps = [
    `Start price: the mid at the decision time was ${price(row.decision_mid, d)}.`,
    `Expected movement: from the previous ${secs(cfg.vol_lookback_ms)} only, volatility scaled to ${H} was ${bps(row.sigma_bps)}.`,
    `Upper barrier ${price(row.upper_barrier, d)}: ${term(cfg.up_multiplier, up)}.`,
    `Lower barrier ${price(row.lower_barrier, d)}: ${term(cfg.down_multiplier, down)}.`,
    `What happened next: within ${H} the mid reached at most +${bps(row.max_up_bps)} and −${bps(row.max_down_bps)}, and ended at ${
      (row.realized_move_bps ?? 0) >= 0 ? '+' : '−'
    }${bps(Math.abs(row.realized_move_bps ?? 0))}.`,
  ]
  const at = (t: number) => `+${secs(t - row.decision_ts_ms)}`
  const tu = row.first_upper_cross_ms
  const td = row.first_lower_cross_ms
  const v = verdict(row)
  let headline: string
  if (row.status_name === 'ambiguous') {
    headline = `No label: both barriers were reached within the same ${cfg.ambiguity_interval_ms} ms`
    steps.push('Which came first cannot be resolved at this resolution, so the sample is dropped.')
  } else if (row.ambiguous) {
    headline = 'NEUTRAL: both barriers were reached too close together to order'
  } else if (v === 'UP') {
    headline = `UP: the upper barrier was reached first, at ${at(tu!)}`
    if (td != null) steps.push(`The lower barrier was reached later (${at(td)}). Only the first one counts.`)
  } else if (v === 'DOWN') {
    headline = `DOWN: the lower barrier was reached first, at ${at(td!)}`
    if (tu != null) steps.push(`The upper barrier was reached later (${at(tu)}). Only the first one counts.`)
  } else {
    headline = `NEUTRAL: neither barrier was reached within ${H}`
    if (row.realized_move_bps) steps.push('The price did move, but not far enough to count.')
  }
  let costNote: string | null = null
  if (spreadBps != null) {
    const cost = cfg.round_trip_fee_bps + spreadBps
    const smallest = Math.min(upper, lower)
    const relation = smallest < cost ? 'smaller than' : 'at least as large as'
    costNote = `The smaller barrier (${bps(smallest)}) is ${relation} the assumed round-trip fee plus spread (${bps(cost)}).${
      smallest < cost ? ' Reaching it would not by itself have paid for a trade: a label describes movement, not profit.' : ''
    }`
  }
  return { headline, steps, costNote }
}

/** Round tick values covering [lo, hi]. */
export function ticks(lo: number, hi: number, count: number): number[] {
  const span = hi - lo
  if (!(span > 0)) return [lo]
  const raw = span / Math.max(1, count)
  const mag = 10 ** Math.floor(Math.log10(raw))
  const step = [1, 2, 5, 10].map((m) => m * mag).find((s) => s >= raw) ?? 10 * mag
  const out: number[] = []
  for (let v = Math.ceil(lo / step) * step; v <= hi + step * 1e-9; v += step) out.push(+v.toFixed(10))
  return out
}

/** Step-after SVG path: a mid-price holds until the next book update. */
export function stepPath(points: [number, number][], x: (t: number) => number, y: (v: number) => number): string {
  return points
    .map(([t, v], i) => (i === 0 ? `M${x(t).toFixed(1)},${y(v).toFixed(1)}` : `H${x(t).toFixed(1)}V${y(v).toFixed(1)}`))
    .join('')
}
