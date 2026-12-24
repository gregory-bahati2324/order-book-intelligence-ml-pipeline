/** Mirrors the responses of backend/app/ml/label_view.py. */
export type LabelName = 'DOWN' | 'NEUTRAL' | 'UP'
export type FindKind = LabelName | 'AMBIGUOUS' | 'UNLABELLED'

export interface LabelConfig {
  horizons_ms: number[]
  primary_horizon_ms: number
  vol_method: 'realized' | 'atr'
  vol_lookback_ms: number
  vol_sample_ms: number
  up_multiplier: number
  down_multiplier: number
  min_move_bps: number
  round_trip_fee_bps: number
  cost_multiple: number
  ambiguity_interval_ms: number
  ambiguity_policy: 'drop' | 'neutral'
}

export type HorizonCounts = Record<
  LabelName | 'ok' | 'incomplete_future_horizon' | 'insufficient_volatility_history' | 'ambiguous',
  number
>

export interface LabelSet {
  run_id: string
  label_id: string
  symbol: string
  exchange: string
  config: LabelConfig
  per_horizon_ms: Record<string, HorizonCounts>
  cadence_ms: number
  first_ts_ms: number
  last_ts_ms: number
}

export interface LabelSets {
  sets: LabelSet[]
  /** Impulse onset label sets (method v2). Absent from servers older than that method. */
  impulse_sets?: ImpulseSet[]
  simulated: boolean
}

/** First decision of a run of UP / DOWN labels, at its stored mid price. */
export interface ImpulseMarker {
  ts_ms: number
  direction: 'UP' | 'DOWN'
  price: number
}

export interface Timeline {
  start_ms: number
  end_ms: number
  bucket_ms: number
  /** [timestamp, mid, segment] */
  path: [number, number, number][]
  counts: Record<'UP' | 'NEUTRAL' | 'DOWN' | 'UNLABELLED', number[]>
  decisions: number
  impulses?: ImpulseMarker[]
}

export interface LabelRow {
  decision_ts_ms: number
  horizon_ms: number
  label: number
  label_name: LabelName | string | null
  status_name: string
  ambiguous: boolean
  decision_mid: number | null
  future_max: number | null
  future_min: number | null
  future_terminal: number | null
  realized_move_bps: number | null
  max_up_bps: number | null
  max_down_bps: number | null
  sigma_bps: number | null
  up_barrier_bps: number | null
  down_barrier_bps: number | null
  upper_barrier: number | null
  lower_barrier: number | null
  first_upper_cross_ms: number | null
  first_lower_cross_ms: number | null
  time_to_move_ms: number | null
}

export interface Detail {
  ts_ms: number
  horizon_ms: number
  context_ms: number
  segment_id: number
  cadence_ms: number
  path: [number, number][]
  horizons: LabelRow[]
  inputs: { values: Record<string, number | null>; flags: string | number | null } | null
}

export interface FindResult {
  ts_ms: number | null
  episodes: number
  position: number | null
}

// ---------------------------------------------------------------- impulse onset labels (v2)
// Mirrors backend/app/ml/config.py (ImpulseLabelConfig), labels_impulse.py and impulse_view.py.

export interface ImpulseConfig {
  vol_method: 'realized' | 'atr'
  vol_lookback_ms: number
  vol_sample_ms: number
  vol_horizon_ms: number
  start_reference: 'origin' | 'onset'
  onset_multiplier: number
  onset_min_bps: number
  sharp_multiplier: number
  sharp_min_bps: number
  sharp_window_ms: number
  significant_multiplier: number
  significant_min_bps: number
  continuation_window_ms: number
  impulse_pullback_fraction: number
  pullback_fraction: number
  round_trip_fee_bps: number
  cost_multiple: number
  max_duration_ms: number
  reversal_fraction: number
  strong_multiplier: number
  strong_min_bps: number
  onset_lead_ms: number
  event_samples: number
  event_sample_spacing_ms: number
  neutral_horizon_ms: number
  neutral_cooldown_ms: number
  neutral_spacing_ms: number
}

export type Outcome = 'movement' | 'false_breakout' | 'overlap_suppressed' | 'incomplete'

export interface ImpulseSet {
  method: 'impulse_onset'
  run_id: string
  label_id: string
  symbol: string
  exchange: string
  config: ImpulseConfig
  outcomes: Record<Outcome, number>
  movements_by_strength: Record<'UP' | 'DOWN', { small: number; strong: number }>
  samples: Record<LabelName, number>
  segments: number
  cadence_ms: number
  first_ts_ms: number
  last_ts_ms: number
}

/** One directional candidate. Completed false_breakout events retain UP/DOWN direction for training; only movement is confirmed. */
export interface ImpulseEvent {
  event_id: number
  segment_id: number
  /** +1 up, -1 down */
  direction: 1 | -1
  label_name: 'UP' | 'DOWN'
  outcome: Outcome
  movement_start_ts: number
  /** Rolling local low/high reference. movement_start_ts may instead use the onset crossing. */
  origin_ts: number
  onset_ts: number
  /** The sharp distance was covered (the first step). */
  sharp_ts: number
  /** Additional continuation after the sharp impulse was reached: the movement is confirmed.
   *  For candidates that were not confirmed this repeats sharp_ts. */
  confirmation_ts: number
  peak_ts: number
  end_ts: number
  origin_price: number
  onset_price: number
  sharp_price: number
  confirm_price: number
  peak_price: number
  sigma_bps: number
  onset_bps: number
  sharp_bps: number
  /** Cumulative move from the origin at continuation confirmation. */
  confirm_bps: number
  strong_bps: number
  peak_bps: number
  /** 0 small, 1 strong, -1 not a confirmed movement. Metadata, never a class. */
  strength: number
  strength_name: 'small' | 'strong' | null
  duration_ms: number
  time_to_confirm_ms: number
}

export interface ImpulseTimeline {
  method: 'impulse_onset'
  start_ms: number
  end_ms: number
  bucket_ms: number
  path: [number, number, number][]
  counts: Record<'UP' | 'NEUTRAL' | 'DOWN' | 'UNLABELLED', number[]>
  decisions: number
  events: ImpulseEvent[]
}

export interface ImpulseDecision {
  ts_ms: number
  label_name: LabelName
  role: 'event' | 'neutral'
  lead_ms: number | null
  decision_mid: number | null
}

export interface ImpulseEventDetail {
  event: ImpulseEvent
  start_ms: number
  end_ms: number
  cadence_ms: number
  path: [number, number][]
  levels: { origin: number; onset: number; sharp: number; confirm: number; strong: number }
  decisions: ImpulseDecision[]
  inputs: { values: Record<string, number | null>; flags: string | number | null } | null
  inputs_ts_ms: number | null
  prev_ts: number | null
  next_ts: number | null
}

export type ImpulseFindKind = 'UP' | 'DOWN' | 'NEUTRAL' | 'STRONG' | 'SMALL' | 'FALSE_BREAKOUT' | 'OVERLAP'

export interface ImpulseSummary {
  UP: number
  DOWN: number
  small: number
  strong: number
  false_breakout: number
  overlap_suppressed: number
  incomplete: number
  samples_UP: number
  samples_DOWN: number
  samples_NEUTRAL: number
  median_time_to_confirm_ms: number | null
  median_peak_bps: number | null
}

export interface ImpulsePreview {
  events: ImpulseEvent[]
  samples: { ts_ms: number; label_name: LabelName; role: 'event' | 'neutral'; event_id: number | null; lead_ms: number | null }[]
  summary: ImpulseSummary
  config: ImpulseConfig
  start_ms: number
  end_ms: number
}
