import { barrierTerms, explain, stepPath, ticks, verdict } from '@/components/labels/labelModel'
import type { LabelConfig, LabelRow } from '@/types/labels'

const cfg: LabelConfig = {
  horizons_ms: [5000], primary_horizon_ms: 5000, vol_method: 'realized', vol_lookback_ms: 60000, vol_sample_ms: 1000,
  up_multiplier: 1.5, down_multiplier: 1.5, min_move_bps: 1, round_trip_fee_bps: 10, cost_multiple: 0,
  ambiguity_interval_ms: 100, ambiguity_policy: 'drop',
}
const row: LabelRow = {
  decision_ts_ms: 1000, horizon_ms: 5000, label: 2, label_name: 'UP', status_name: 'ok', ambiguous: false,
  decision_mid: 2000, future_max: 2001, future_min: 1999.9, future_terminal: 2001, realized_move_bps: 5, max_up_bps: 5,
  max_down_bps: 0.5, sigma_bps: 2, up_barrier_bps: 3, down_barrier_bps: 3, upper_barrier: 2000.6, lower_barrier: 1999.4,
  first_upper_cross_ms: 4700, first_lower_cross_ms: null, time_to_move_ms: 3700,
}

describe('label explanations', () => {
  it('says which barrier was reached and when', () => {
    expect(explain(row, cfg, 0.5).headline).toBe('UP: the upper barrier was reached first, at +3.7 s')
  })
  it('names the term that set the barrier', () => {
    expect(barrierTerms(cfg, 2, 1.5, 3, 0.5).setBy).toBe('volatility')
    expect(barrierTerms(cfg, 0.1, 1.5, 1, 0.5).setBy).toBe('minimum move')
    expect(barrierTerms({ ...cfg, cost_multiple: 1 }, 2, 1.5, 10.5, 0.5).setBy).toBe('trading cost')
  })
  it('warns when a barrier is smaller than trading costs', () => {
    expect(explain(row, cfg, 0.5).costNote).toContain('smaller than')
    expect(explain(row, cfg, null).costNote).toBeNull()
  })
  it('never presents a missing outcome as NEUTRAL', () => {
    const cut: LabelRow = { ...row, label: -1, status_name: 'incomplete_future_horizon', sigma_bps: null }
    expect(verdict(cut)).toBe('NONE')
    expect(explain(cut, cfg, 0.5).headline).toMatch(/^No label/)
  })
  it('draws prices as steps and picks round ticks', () => {
    expect(stepPath([[0, 1], [1, 2]], (t) => t, (v) => v)).toBe('M0.0,1.0H1.0V2.0')
    expect(ticks(0, 10, 5)).toEqual([0, 2, 4, 6, 8, 10])
  })
})
