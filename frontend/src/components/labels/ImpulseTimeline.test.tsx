import { render } from '@testing-library/react'
import { ImpulseTimeline } from '@/components/labels/ImpulseTimeline'
import type { ImpulseEvent, ImpulseTimeline as Data } from '@/types/labels'

const event = (id: number, over: Partial<ImpulseEvent>): ImpulseEvent => ({
  event_id: id, segment_id: 0, direction: 1, label_name: 'UP', outcome: 'movement',
  movement_start_ts: 1_000, origin_ts: 1_000, onset_ts: 1_200, sharp_ts: 1_400, confirmation_ts: 1_700, peak_ts: 3_000, end_ts: 4_000,
  origin_price: 2000, onset_price: 2000.1, sharp_price: 2000.3, confirm_price: 2000.5, peak_price: 2001, sigma_bps: 1.5,
  onset_bps: 0.75, sharp_bps: 1.5, confirm_bps: 2.25, strong_bps: 4.5, peak_bps: 5, strength: 0, strength_name: 'small',
  duration_ms: 2000, time_to_confirm_ms: 700, ...over,
})
const path: [number, number, number][] = [0, 500, 1_000, 1_500, 2_000, 2_500, 3_000, 3_500, 4_000, 4_500, 5_000].map((t, i) => [t, 2000 + (i % 5) * 0.2, 0])
const data: Data = {
  method: 'impulse_onset', start_ms: 0, end_ms: 6_000, bucket_ms: 500, path,
  counts: { UP: [0, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0], NEUTRAL: [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1, 0], DOWN: [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0], UNLABELLED: new Array(12).fill(0) as number[] },
  decisions: 2,
  events: [
    event(1, {}),
    event(2, { direction: -1, label_name: 'DOWN', movement_start_ts: 4_200, origin_ts: 4_200, onset_ts: 4_300, sharp_ts: 4_400, confirmation_ts: 4_600, peak_ts: 5_000, end_ts: 5_500, strength: 1, strength_name: 'strong' }),
    event(3, { outcome: 'false_breakout', movement_start_ts: 2_000, origin_ts: 2_000, strength: -1, strength_name: null }),
  ],
}

describe('ImpulseTimeline', () => {
  it('draws the start, sharp move, continuation and peak of every movement in the UP / DOWN colour classes', () => {
    const { container } = render(<ImpulseTimeline data={data} compare={null} selected={null} showRejected onPick={() => {}} />)
    expect(container.querySelectorAll('circle.lbl-impulse.up')).toHaveLength(1)
    expect(container.querySelectorAll('circle.lbl-impulse.down')).toHaveLength(1)
    expect(container.querySelectorAll('circle.imp-sharp')).toHaveLength(2) // end of the sharp move
    expect(container.querySelectorAll('path.imp-confirm')).toHaveLength(2) // continuation reached
    expect(container.querySelectorAll('rect.imp-peak')).toHaveLength(2)
    expect(container.querySelectorAll('path.imp-leg.strong.down')).toHaveLength(1)
    expect(container.querySelectorAll('path.imp-leg.small.up')).toHaveLength(1)
  })
  it('places a marker at the event time and its price on the price line', () => {
    const { container } = render(<ImpulseTimeline data={data} compare={null} selected={null} showRejected={false} onPick={() => {}} />)
    const up = container.querySelector('circle.lbl-impulse.up')!
    const down = container.querySelector('circle.lbl-impulse.down')!
    // later in time = further right; prices differ only through the same y scale
    expect(Number(up.getAttribute('cx'))).toBeLessThan(Number(down.getAttribute('cx')))
    expect(up.getAttribute('cy')).toBe(down.getAttribute('cy')) // both origins are 2000
  })
  it('hides rejected candidates unless asked, and shows a second lane when comparing', () => {
    const hidden = render(<ImpulseTimeline data={data} compare={null} selected={null} showRejected={false} onPick={() => {}} />)
    expect(hidden.container.querySelectorAll('circle.imp-rej')).toHaveLength(0)
    hidden.unmount()
    const shown = render(<ImpulseTimeline data={data} compare={[event(9, {})]} selected={null} showRejected onPick={() => {}} />)
    expect(shown.container.querySelectorAll('circle.imp-rej')).toHaveLength(1)
    expect(shown.container.querySelector('circle.imp-rej.false-breakout.up')).toBeTruthy()
    expect(shown.container.querySelectorAll('rect.imp-bar')).toHaveLength(3 + 1 + 0) // A: 3 events, B: 1
    expect(shown.container.querySelector('rect.imp-bar.false-breakout.up')).toBeTruthy()
    expect(shown.getByText('A')).toBeTruthy()
    expect(shown.getByText('B')).toBeTruthy()
  })
})
