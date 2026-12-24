/** Pure helpers of the impulse-onset explorer: parameter documentation, plain-language
 *  explanations, presets and comparison rows. Mirrors backend/app/ml/labels_impulse.py. */
import { secs } from '@/components/labels/labelModel'
import type { ImpulseConfig, ImpulseEvent, ImpulseSummary, Outcome } from '@/types/labels'

export const OUTCOME_TEXT: Record<Outcome, string> = {
  movement: 'Qualifying movement',
  false_breakout: 'False breakout (sharp, but it did not continue)',
  overlap_suppressed: 'Suppressed (overlaps another movement)',
  incomplete: 'Unknown (data ended before it could be verified)',
}

export const INPUT_NAMES: Record<string, string> = {
  spread_bps: 'Spread (bps)', obi_1: 'Imbalance, best level', obi_5: 'Imbalance, 5 levels',
  ofi_scaled_5000: 'Order-flow imbalance, 5 s (scaled)', delta_ratio_5000: 'Aggressive buy/sell balance, 5 s',
  momentum_bps: 'Momentum (bps)', rvol_bps_5000: 'Realized volatility, 5 s (bps)',
}

export type ParamGroup = 'Volatility adjustment' | 'Onset' | 'Sharp move' | 'Continuation' | 'Follow-through and strength' | 'Movement samples' | 'Neutral samples'

export interface ParamMeta {
  key: keyof ImpulseConfig
  label: string
  group: ParamGroup
  unit: string
  step?: number
  min?: number
  /** What it does, in one or two sentences. Kept in step with docs/ml/IMPULSE_ONSET_LABELS.md. */
  help: string
}

export const PARAMS: ParamMeta[] = [
  { key: 'vol_method', label: 'Volatility method', group: 'Volatility adjustment', unit: '', help: 'How the recent price noise is measured: realized (root mean square of returns) or atr (average high-low range).' },
  { key: 'vol_lookback_ms', label: 'Volatility lookback', group: 'Volatility adjustment', unit: 'ms', step: 1000, min: 2000, help: 'History before the movement origin used to measure volatility. Samples with less history than this are not labelled.' },
  { key: 'vol_sample_ms', label: 'Volatility sampling step', group: 'Volatility adjustment', unit: 'ms', step: 100, min: 100, help: 'Spacing of the price samples inside the lookback (realized) or bar length multiple.' },
  { key: 'vol_horizon_ms', label: 'Volatility time scale', group: 'Volatility adjustment', unit: 'ms', step: 500, min: 0, help: 'Time scale the volatility is quoted for. 0 uses the sharp time limit.' },
  { key: 'start_reference', label: 'Movement starts at', group: 'Onset', unit: '', help: 'origin: the rolling local low/high used as the measuring reference (strictest: the input ends before the departure). onset: the first moment price is one onset threshold away from that reference.' },
  { key: 'onset_multiplier', label: 'Onset distance', group: 'Onset', unit: '× volatility', step: 0.1, min: 0, help: 'How far the price must leave the origin to count as the first departure (onset_ts). It moves movement_start_ts only when the movement starts at the onset; it never changes which movements qualify.' },
  { key: 'onset_min_bps', label: 'Onset floor', group: 'Onset', unit: 'bps', step: 0.1, min: 0.1, help: 'The onset distance is never smaller than this, however quiet the market.' },
  { key: 'sharp_multiplier', label: 'Sharp distance', group: 'Sharp move', unit: '× volatility', step: 0.1, min: 0, help: 'Step 1: the price must move this far from the point, fast. Raise it to demand sharper moves.' },
  { key: 'sharp_min_bps', label: 'Sharp floor', group: 'Sharp move', unit: 'bps', step: 0.5, min: 0.1, help: 'The sharp distance is never smaller than this. Keeps tiny jumps out in a quiet market.' },
  { key: 'sharp_window_ms', label: 'Sharp time limit', group: 'Sharp move', unit: 'ms', step: 100, min: 100, help: 'The sharp distance must be covered within this time of the point. A slower start is not sharp. Also the window the origin is searched in.' },
  { key: 'significant_multiplier', label: 'Continuation distance', group: 'Continuation', unit: '× volatility', step: 0.1, min: 0, help: 'Step 2: additional same-direction movement required beyond the peak reached by the sharp impulse. This must happen after the impulse.' },
  { key: 'significant_min_bps', label: 'Continuation floor', group: 'Continuation', unit: 'bps', step: 0.5, min: 0.1, help: 'Minimum additional price movement required after the sharp impulse peak.' },
  { key: 'continuation_window_ms', label: 'Continuation time limit', group: 'Continuation', unit: 'ms', step: 1000, min: 100, help: 'Time allowed after the sharp impulse to achieve the additional continuation distance. Otherwise the move stalled and is a false breakout.' },
  { key: 'impulse_pullback_fraction', label: 'Impulse pullback allowed', group: 'Sharp move', unit: 'fraction of sharp distance', step: 0.01, min: 0, help: 'Maximum retracement from the running high/low while the sharp impulse is forming. Default 0 means no pullback is accepted during the impulse.' },
  { key: 'pullback_fraction', label: 'Continuation pullback allowed', group: 'Continuation', unit: 'fraction of sharp distance', step: 0.01, min: 0, help: 'Maximum retracement from the running high/low after the impulse. Default 0.1 allows only 10% of the sharp distance.' },
  { key: 'cost_multiple', label: 'Trading-cost multiple', group: 'Continuation', unit: '× (fee + spread)', step: 0.5, min: 0, help: 'If above 0, the additional continuation distance is at least this multiple of fee plus spread. 0 turns the cost floor off.' },
  { key: 'round_trip_fee_bps', label: 'Round-trip fee', group: 'Continuation', unit: 'bps', step: 0.5, min: 0, help: 'Your fee assumption for the cost floor. Has no effect while the cost multiple is 0.' },
  { key: 'max_duration_ms', label: 'Maximum duration', group: 'Follow-through and strength', unit: 'ms', step: 1000, min: 1000, help: 'A confirmed movement is followed at most this long after its origin (this ends its extent and sets its peak). Must cover the two time limits above.' },
  { key: 'reversal_fraction', label: 'Reversal fraction', group: 'Follow-through and strength', unit: 'fraction of gain', step: 0.05, min: 0.05, help: 'After confirmation the movement ends when this fraction of its gain is given back. Higher keeps trends with deep pullbacks in one piece.' },
  { key: 'strong_multiplier', label: 'Strong distance', group: 'Follow-through and strength', unit: '× volatility', step: 0.1, min: 0, help: 'A movement whose peak reaches this is tagged strong, otherwise small. Same label either way.' },
  { key: 'strong_min_bps', label: 'Strong floor', group: 'Follow-through and strength', unit: 'bps', step: 0.5, min: 0.1, help: 'Floor of the total peak distance used for strong metadata.' },
  { key: 'onset_lead_ms', label: 'Lead before onset', group: 'Movement samples', unit: 'ms', step: 100, min: 1, help: 'The UP/DOWN decision is at least this long before the movement starts, so its input ends strictly before it.' },
  { key: 'event_samples', label: 'Decisions per movement', group: 'Movement samples', unit: 'count', step: 1, min: 1, help: 'How many decisions are taken before each movement, stepping back from the first.' },
  { key: 'event_sample_spacing_ms', label: 'Spacing of those decisions', group: 'Movement samples', unit: 'ms', step: 100, min: 1, help: 'Time between the decisions of one movement.' },
  { key: 'neutral_horizon_ms', label: 'Quiet horizon', group: 'Neutral samples', unit: 'ms', step: 500, min: 100, help: 'A neutral decision promises no movement starts within this time after it.' },
  { key: 'neutral_cooldown_ms', label: 'Quiet after a movement', group: 'Neutral samples', unit: 'ms', step: 500, min: 0, help: 'No neutral decisions this soon after a movement or false breakout ends.' },
  { key: 'neutral_spacing_ms', label: 'Neutral spacing', group: 'Neutral samples', unit: 'ms', step: 500, min: 100, help: 'Minimum time between two neutral decisions. Larger gives fewer, more independent neutrals.' },
]

export const GROUPS: ParamGroup[] = [...new Set(PARAMS.map((p) => p.group))]

/** The same consistency rules the server enforces, so a bad edit is explained before a request. */
export function validate(c: ImpulseConfig): string | null {
  if (c.sharp_multiplier < c.onset_multiplier || c.sharp_min_bps < c.onset_min_bps) return 'The sharp distance must not be smaller than the onset distance.'
  if (c.strong_multiplier < c.significant_multiplier || c.strong_min_bps < c.significant_min_bps) return 'The strong distance must not be smaller than the significant distance.'
  if (c.sharp_window_ms <= 0 || c.continuation_window_ms <= 0) return 'The sharp and continuation time limits must be positive.'
  if (c.max_duration_ms < c.sharp_window_ms + c.continuation_window_ms) return 'The maximum duration must cover the sharp time limit plus the continuation time limit.'
  if (c.impulse_pullback_fraction < 0 || c.impulse_pullback_fraction >= 1) return 'The impulse pullback allowed must be at least 0 and below 1.'
  if (c.pullback_fraction < 0 || c.pullback_fraction >= 1) return 'The continuation pullback allowed must be at least 0 and below 1.'
  if (c.reversal_fraction <= 0 || c.reversal_fraction >= 1) return 'The reversal fraction must be above 0 and below 1.'
  if (c.onset_min_bps <= 0) return 'The onset floor must be positive.'
  if (c.vol_sample_ms <= 0 || c.vol_lookback_ms < 2 * c.vol_sample_ms) return 'The volatility lookback must cover at least two sampling steps.'
  if (c.onset_lead_ms < 1 || c.event_samples < 1 || c.event_sample_spacing_ms < 1) return 'Lead, decisions per movement and their spacing must be at least 1.'
  if (c.neutral_horizon_ms <= 0 || c.neutral_spacing_ms <= 0 || c.neutral_cooldown_ms < 0) return 'Neutral horizon and spacing must be positive.'
  return null
}

/** Only the parameters whose value differs from the base: what a preview request carries. */
export function changed(base: ImpulseConfig, edit: ImpulseConfig): Partial<ImpulseConfig> {
  const out: Record<string, unknown> = {}
  for (const p of PARAMS) if (edit[p.key] !== base[p.key]) out[p.key] = edit[p.key]
  return out as Partial<ImpulseConfig>
}

const round = (v: number, d = 2) => +v.toFixed(d)

/** A starting point for experiments: the sharp, significant and strong distances scaled
 *  together, kept consistent. The time limits and the pullback are left alone. */
export function preset(base: ImpulseConfig, kind: 'stricter' | 'looser'): ImpulseConfig {
  const f = kind === 'stricter' ? 1.5 : 0.7
  const sharp_multiplier = round(Math.max(base.onset_multiplier, base.sharp_multiplier * f))
  const sharp_min_bps = round(Math.max(base.onset_min_bps, base.sharp_min_bps * f))
  const significant_multiplier = round(Math.max(sharp_multiplier, base.significant_multiplier * f))
  const significant_min_bps = round(Math.max(sharp_min_bps, base.significant_min_bps * f))
  return {
    ...base, sharp_multiplier, sharp_min_bps, significant_multiplier, significant_min_bps,
    strong_multiplier: round(Math.max(significant_multiplier, base.strong_multiplier * f)),
    strong_min_bps: round(Math.max(significant_min_bps, base.strong_min_bps * f)),
  }
}

export interface Explanation { headline: string; steps: string[] }

const bps = (v: number) => `${v.toFixed(2)} bps`
const at = (ms: number, start: number) => `${ms >= start ? '+' : '−'}${Math.abs(ms - start)} ms`

/** What happened and why it was (or was not) labelled, in order. */
export function describeEvent(e: ImpulseEvent): Explanation {
  const dir = e.direction > 0 ? 'upward' : 'downward'
  const steps = [
    `Origin: the rolling local reference was ${e.origin_price} (${at(e.origin_ts, e.movement_start_ts)} from the movement start). It is a measuring anchor, not a reversal requirement. Volatility just before was ${bps(e.sigma_bps)}.`,
    `Onset ${at(e.onset_ts, e.movement_start_ts)}: it began to leave, ${bps(e.onset_bps)} ${dir}.`,
    `Step 1, sharp ${at(e.sharp_ts, e.movement_start_ts)}: it covered ${bps(e.sharp_bps)} ${dir} within ${secs(e.sharp_ts - e.origin_ts)}.`,
  ]
  if (e.outcome === 'movement') {
    steps.unshift('Movement start is the time every input sequence of this movement must end before.')
    steps.push(`Step 2, continuation ${at(e.confirmation_ts, e.movement_start_ts)}: after the sharp impulse it extended in the same direction to a cumulative move of ${bps(e.confirm_bps)}, ${secs(e.confirmation_ts - e.sharp_ts)} later.`)
    steps.push(`It then peaked at ${bps(e.peak_bps)} after ${secs(e.duration_ms)} and ended ${at(e.end_ts, e.movement_start_ts)}. Strength: ${e.strength_name} (the strong distance was ${bps(e.strong_bps)}).`)
    return { headline: `${e.label_name} movement (${e.strength_name})`, steps }
  }
  if (e.outcome === 'false_breakout') {
    steps.push(`The completed sharp impulse failed continuation: the cumulative move reached ${bps(e.confirm_bps)} and its best was ${bps(e.peak_bps)} before stalling or exceeding the continuation pullback limit (${at(e.end_ts, e.movement_start_ts)}). It is not a confirmed movement and is not NEUTRAL. Its direction (${e.label_name}) is retained as a training class, and eligible decisions before this candidate are selected for that directional class.`)
    return { headline: `${e.label_name} training candidate — false breakout`, steps }
  } else if (e.outcome === 'overlap_suppressed') {
    steps.push('It overlaps a movement confirmed earlier, or only undoes a false breakout, so it is not counted as a separate movement and no decision near it is labelled.')
  } else {
    steps.push('The data ended before step 2 could be judged, so its outcome is unknown and it is not labelled.')
  }
  return { headline: OUTCOME_TEXT[e.outcome], steps }
}

/** The part of the path between a movement's start and its peak. */
export function leg(path: [number, number, number?][], e: Pick<ImpulseEvent, 'movement_start_ts' | 'peak_ts'>): [number, number][] {
  return path.filter((p) => p[0] >= e.movement_start_ts && p[0] <= e.peak_ts).map((p) => [p[0], p[1]])
}

export interface CompareRow { label: string; a: number | null; b: number | null; delta: number | null; digits: number }

export function compareRows(a: ImpulseSummary, b: ImpulseSummary): CompareRow[] {
  const row = (label: string, x: number | null, y: number | null, digits = 0): CompareRow =>
    ({ label, a: x, b: y, delta: x == null || y == null ? null : round(y - x, digits), digits })
  return [
    row('UP movements', a.UP, b.UP), row('DOWN movements', a.DOWN, b.DOWN),
    row('…of which small', a.small, b.small), row('…of which strong', a.strong, b.strong),
    row('False breakouts', a.false_breakout, b.false_breakout),
    row('Suppressed overlaps', a.overlap_suppressed, b.overlap_suppressed),
    row('UP decisions', a.samples_UP, b.samples_UP), row('DOWN decisions', a.samples_DOWN, b.samples_DOWN),
    row('NEUTRAL decisions', a.samples_NEUTRAL, b.samples_NEUTRAL),
    row('Median time to confirm (ms)', a.median_time_to_confirm_ms, b.median_time_to_confirm_ms),
    row('Median peak (bps)', a.median_peak_bps, b.median_peak_bps, 2),
  ]
}

/** The share of decisions in each class; the number to watch when tuning for balance. */
export function classShares(s: Pick<ImpulseSummary, 'samples_UP' | 'samples_DOWN' | 'samples_NEUTRAL'>): { UP: number; DOWN: number; NEUTRAL: number } {
  const n = s.samples_UP + s.samples_DOWN + s.samples_NEUTRAL
  return n === 0 ? { UP: 0, DOWN: 0, NEUTRAL: 0 } : { UP: s.samples_UP / n, DOWN: s.samples_DOWN / n, NEUTRAL: s.samples_NEUTRAL / n }
}
