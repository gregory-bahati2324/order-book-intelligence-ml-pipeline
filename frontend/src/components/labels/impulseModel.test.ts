import { changed, classShares, compareRows, describeEvent, GROUPS, leg, PARAMS, preset, validate } from '@/components/labels/impulseModel'
import type { ImpulseConfig, ImpulseEvent, ImpulseSummary } from '@/types/labels'

/** Same values as the backend defaults (ImpulseLabelConfig). */
const base: ImpulseConfig = {
  vol_method: 'realized', vol_lookback_ms: 60000, vol_sample_ms: 1000, vol_horizon_ms: 0,
  start_reference: 'origin', onset_multiplier: 0.5, onset_min_bps: 0.5,
  sharp_multiplier: 1.5, sharp_min_bps: 2, sharp_window_ms: 1000,
  significant_multiplier: 3, significant_min_bps: 4, continuation_window_ms: 10000, impulse_pullback_fraction: 0, pullback_fraction: 0.1,
  round_trip_fee_bps: 10, cost_multiple: 0, max_duration_ms: 20000, reversal_fraction: 0.5,
  strong_multiplier: 5, strong_min_bps: 8,
  onset_lead_ms: 100, event_samples: 1, event_sample_spacing_ms: 500,
  neutral_horizon_ms: 5000, neutral_cooldown_ms: 3000, neutral_spacing_ms: 5000,
}
const ev = (over: Partial<ImpulseEvent> = {}): ImpulseEvent => ({
  event_id: 1, segment_id: 0, direction: 1, label_name: 'UP', outcome: 'movement',
  movement_start_ts: 10_000, origin_ts: 10_000, onset_ts: 10_200, sharp_ts: 10_400, confirmation_ts: 11_600, peak_ts: 12_000, end_ts: 13_000,
  origin_price: 2000, onset_price: 2000.1, sharp_price: 2000.3, confirm_price: 2000.6, peak_price: 2001, sigma_bps: 1.5,
  onset_bps: 0.75, sharp_bps: 2.25, confirm_bps: 4.5, strong_bps: 7.5, peak_bps: 8, strength: 1, strength_name: 'strong',
  duration_ms: 2000, time_to_confirm_ms: 1600, ...over,
})
const summary = (over: Partial<ImpulseSummary> = {}): ImpulseSummary => ({
  UP: 10, DOWN: 8, small: 12, strong: 6, false_breakout: 2, overlap_suppressed: 1, incomplete: 0,
  samples_UP: 10, samples_DOWN: 8, samples_NEUTRAL: 20, median_time_to_confirm_ms: 600, median_peak_bps: 3.5, ...over,
})

describe('parameter documentation', () => {
  it('documents every configurable parameter exactly once, with an explanation', () => {
    const keys = PARAMS.map((p) => p.key).sort()
    expect(keys).toEqual(Object.keys(base).sort())
    expect(new Set(keys).size).toBe(keys.length)
    for (const p of PARAMS) expect(p.help.length).toBeGreaterThan(20)
    expect(GROUPS).toContain('Neutral samples')
  })
})

describe('validate', () => {
  it('accepts the defaults and mirrors the server rules', () => {
    expect(validate(base)).toBeNull()
    expect(validate({ ...base, sharp_multiplier: 0.2 })).toMatch(/sharp distance/)
    expect(validate({ ...base, strong_min_bps: 3 })).toMatch(/strong distance/)
    expect(validate({ ...base, max_duration_ms: 5000 })).toMatch(/maximum duration/)
    expect(validate({ ...base, impulse_pullback_fraction: 1 })).toMatch(/impulse pullback/)
    expect(validate({ ...base, pullback_fraction: 1 })).toMatch(/continuation pullback/)
    expect(validate({ ...base, reversal_fraction: 0 })).toMatch(/reversal/)
    expect(validate({ ...base, sharp_window_ms: 0 })).toMatch(/time limits/)
    expect(validate({ ...base, onset_lead_ms: 0 })).toMatch(/Lead/)
    expect(validate({ ...base, neutral_spacing_ms: 0 })).toMatch(/Neutral/)
  })
})

describe('changed / preset', () => {
  it('lists only edited parameters', () => {
    expect(changed(base, base)).toEqual({})
    expect(changed(base, { ...base, onset_multiplier: 0.3, vol_method: 'atr' })).toEqual({ onset_multiplier: 0.3, vol_method: 'atr' })
  })
  it('presets stay valid and move the sensitivity the right way, leaving time limits alone', () => {
    const strict = preset(base, 'stricter')
    const loose = preset(base, 'looser')
    expect(validate(strict)).toBeNull()
    expect(validate(loose)).toBeNull()
    expect(strict.sharp_multiplier).toBeGreaterThan(base.sharp_multiplier)
    expect(loose.significant_multiplier).toBeLessThan(base.significant_multiplier)
    expect(loose.sharp_multiplier).toBeGreaterThanOrEqual(base.onset_multiplier)
    expect(strict.strong_multiplier).toBeGreaterThanOrEqual(strict.significant_multiplier)
    expect(strict.sharp_window_ms).toBe(base.sharp_window_ms)
    expect(strict.pullback_fraction).toBe(base.pullback_fraction)
    expect(loose.onset_multiplier).toBe(base.onset_multiplier)
  })
  it('never lets a looser preset fall below the onset distance', () => {
    const tight = { ...base, onset_multiplier: 1.4, onset_min_bps: 1.9 }
    const loose = preset(tight, 'looser')
    expect(loose.sharp_multiplier).toBeGreaterThanOrEqual(1.4)
    expect(loose.sharp_min_bps).toBeGreaterThanOrEqual(1.9)
    expect(validate(loose)).toBeNull()
  })
})

describe('describeEvent', () => {
  it('explains a qualifying movement as sharp move then continuation, and names its strength', () => {
    const d = describeEvent(ev())
    expect(d.headline).toBe('UP movement (strong)')
    const text = d.steps.join(' ')
    expect(text).toMatch(/Onset \+200 ms/)
    expect(text).toMatch(/Step 1, sharp \+400 ms/)
    expect(text).toMatch(/Step 2, continuation \+1600 ms/)
    expect(text).toMatch(/peaked at 8.00 bps/)
    expect(d.steps[0]).toMatch(/must end before/)
  })
  it('keeps false-breakout direction as a training class without calling it a confirmed movement', () => {
    const fb = describeEvent(ev({ outcome: 'false_breakout', strength: -1, strength_name: null, confirmation_ts: 10_400 }))
    expect(fb.headline).toMatch(/UP training candidate.*false breakout/)
    expect(fb.steps.join(' ')).toMatch(/failed continuation/)
    expect(fb.steps.join(' ')).toMatch(/not a confirmed movement/)
    expect(fb.steps.join(' ')).toMatch(/direction \(UP\) is retained as a training class/)
    expect(describeEvent(ev({ outcome: 'overlap_suppressed' })).steps.join(' ')).toMatch(/undoes a false breakout/)
    expect(describeEvent(ev({ outcome: 'incomplete' })).headline).toMatch(/Unknown/)
  })
  it('shows the origin separately when the movement starts at the onset', () => {
    const d = describeEvent(ev({ movement_start_ts: 10_200, origin_ts: 10_000 }))
    expect(d.steps.join(' ')).toMatch(/−200 ms from the movement start/)
  })
})

describe('leg / compare', () => {
  it('keeps only the path between start and peak', () => {
    const path: [number, number, number][] = [[9_000, 1, 0], [10_000, 2, 0], [11_000, 3, 0], [12_000, 4, 0], [13_000, 3, 0]]
    expect(leg(path, ev())).toEqual([[10_000, 2], [11_000, 3], [12_000, 4]])
  })
  it('compares two summaries row by row', () => {
    const rows = compareRows(summary(), summary({ UP: 6, samples_NEUTRAL: 30, median_time_to_confirm_ms: null, median_peak_bps: 4.25 }))
    const by = Object.fromEntries(rows.map((r) => [r.label, r]))
    expect(by['UP movements']!.delta).toBe(-4)
    expect(by['NEUTRAL decisions']!.delta).toBe(10)
    expect(by['Median time to confirm (ms)']!.delta).toBeNull()
    expect(by['Median peak (bps)']!.delta).toBe(0.75)
  })
  it('reports class shares that add up to one', () => {
    const s = classShares(summary())
    expect(s.UP + s.DOWN + s.NEUTRAL).toBeCloseTo(1)
    expect(classShares({ samples_UP: 0, samples_DOWN: 0, samples_NEUTRAL: 0 })).toEqual({ UP: 0, DOWN: 0, NEUTRAL: 0 })
  })
})
