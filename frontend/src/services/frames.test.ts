import { parseFrame } from '@/services/frames'
import { analyticsFrame, bookFrame, heatFrame, statusFrame } from '@/test/fakes'

const j = (o: unknown) => JSON.stringify(o)

describe('parseFrame', () => {
  it('accepts well-formed frames of every data type', () => {
    expect(parseFrame(j(bookFrame()))?.type).toBe('book')
    expect(parseFrame(j(analyticsFrame()))?.type).toBe('analytics')
    expect(parseFrame(j(statusFrame(true)))?.type).toBe('status')
    expect(parseFrame(j(heatFrame(1, [[99, 1]], [[101, 2]])))?.type).toBe('heatmap')
    expect(parseFrame(j({ type: 'trades', symbol: 'X', dropped: 0, trades: [{ id: 1, price: 1, qty: 1, side: 'buy', ts_ms: 1 }] }))?.type).toBe('trades')
    expect(parseFrame(j({ type: 'hello', symbol: 'X' }))?.type).toBe('hello')
    expect(parseFrame(j({ type: 'pong' }))?.type).toBe('pong')
  })

  it('rejects non-strings, bad JSON, non-objects and unknown types', () => {
    for (const raw of [42, null, undefined, new ArrayBuffer(2), 'not json', '[]', '"x"', '{}', '{"type":"mystery"}']) {
      expect(parseFrame(raw)).toBeNull()
    }
  })

  it('rejects a book with missing or non-finite fields instead of half-trusting it', () => {
    expect(parseFrame(j({ ...bookFrame(), bids: [[1, 2, 3]] }))).toBeNull() // level too short
    expect(parseFrame(j({ ...bookFrame(), bids: [[1, 'x', 3, 0]] }))).toBeNull()
    expect(parseFrame(j({ ...bookFrame(), ts_ms: undefined }))).toBeNull()
    expect(parseFrame(j({ ...bookFrame(), max_cum: null }))).toBeNull()
    expect(parseFrame('{"type":"book","ts_ms":1,"seq":1,"bids":[],"asks":[],"mid":null,"best_bid":null,"best_ask":null,"spread":null,"max_qty":0,"max_cum":0}')?.type).toBe('book')
  })

  it('rejects malformed status, trades, analytics and heatmap frames', () => {
    expect(parseFrame(j({ ...statusFrame(true), sync_state: 'weird' }))).toBeNull()
    expect(parseFrame(j({ ...statusFrame(true), book_valid: 'yes' }))).toBeNull()
    expect(parseFrame(j({ type: 'trades', dropped: 0, trades: [{ id: 1, price: 1, qty: 1, side: 'long', ts_ms: 1 }] }))).toBeNull()
    expect(parseFrame(j({ ...analyticsFrame(), pressure: { direction: 'bullish' } }))).toBeNull()
    expect(parseFrame(j({ ...heatFrame(1, [], []), bucket: 0 }))).toBeNull()
    expect(parseFrame(j({ type: 'error', code: 1 }))).toBeNull()
  })
})
