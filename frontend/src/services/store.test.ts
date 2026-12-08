import { MarketStore, type MarketState } from '@/services/store'
import type { ConnectionInfo } from '@/services/socket'
import { analyticsFrame, bookFrame, heatFrame, statusFrame } from '@/test/fakes'
import type { TradesFrame } from '@/types/market'

const open: ConnectionInfo = { state: 'open', attempt: 0, nextRetryAt: null, lastCloseCode: null, lastError: null, reconnects: 0 }
const mk = (state: ConnectionInfo['state']): ConnectionInfo => ({ ...open, state })
const trades = (ids: number[], dropped = 0): TradesFrame => ({
  type: 'trades', symbol: 'BTCUSDT', dropped,
  trades: ids.map((id) => ({ id, price: 100, qty: 1, side: id % 2 ? 'buy' : 'sell', ts_ms: id })),
})

function live() {
  const s = new MarketStore('btcusdt')
  s.setConnection(open)
  return s
}

describe('MarketStore validity rules', () => {
  it('starts with nothing to show', () => {
    const s = new MarketStore('btcusdt')
    expect(s.getState()).toMatchObject({ symbol: 'BTCUSDT', book: null, analytics: null, bookValid: false, syncState: 'unknown' })
  })

  it('shows book and analytics when valid', () => {
    const s = live()
    s.applyFrame(statusFrame(true))
    s.applyFrame(bookFrame())
    s.applyFrame(analyticsFrame())
    expect(s.getState()).toMatchObject({ bookValid: true, syncState: 'synced' })
    expect(s.getState().book?.best_bid).toBe(100)
    expect(s.getState().analytics?.pressure.direction).toBe('bullish')
  })

  it('clears book and analytics the moment the server says the book is invalid', () => {
    const s = live()
    s.applyFrame(statusFrame(true))
    s.applyFrame(bookFrame())
    s.applyFrame(analyticsFrame())
    s.applyFrame(statusFrame(false, 'invalid'))
    expect(s.getState()).toMatchObject({ book: null, analytics: null, bookValid: false, syncState: 'invalid' })
  })

  it('ignores book/analytics frames that arrive while the book is known to be invalid', () => {
    const s = live()
    s.applyFrame(statusFrame(false, 'syncing'))
    s.applyFrame(bookFrame())
    s.applyFrame(analyticsFrame())
    expect(s.getState().book).toBeNull()
    expect(s.getState().analytics).toBeNull()
    s.applyFrame(statusFrame(true))
    s.applyFrame(bookFrame())
    expect(s.getState().book).not.toBeNull()
  })

  it('clears everything on disconnect: we cannot vouch for data we no longer receive', () => {
    const s = live()
    s.applyFrame(statusFrame(true))
    s.applyFrame(bookFrame())
    s.applyFrame(analyticsFrame())
    for (const st of ['reconnecting', 'closed', 'rejected'] as const) {
      s.applyFrame(bookFrame())
      s.setConnection(mk(st))
      expect(s.getState()).toMatchObject({ book: null, analytics: null, bookValid: false })
      s.setConnection(open)
      s.applyFrame(statusFrame(true))
    }
  })

  it('ignores frames for another symbol (late frames after a switch)', () => {
    const s = live()
    s.applyFrame(statusFrame(true))
    s.applyFrame(bookFrame({ symbol: 'ETHUSDT' }))
    expect(s.getState().book).toBeNull()
  })

  it('emits invalidate once when an open, valid stream goes bad', () => {
    const s = live()
    const fn = vi.fn()
    s.on('invalidate', fn)
    s.applyFrame(statusFrame(false, 'invalid'))
    s.setConnection(mk('reconnecting'))
    expect(fn).toHaveBeenCalledTimes(2) // once for the status, once for the drop
  })
})

describe('MarketStore streams', () => {
  it('keeps trades newest-first, bounded, and accumulates reported drops', () => {
    const s = live()
    s.applyFrame(trades([1, 2, 3]))
    expect(s.getState().trades.map((t) => t.id)).toEqual([3, 2, 1])
    s.applyFrame(trades(Array.from({ length: 400 }, (_, i) => 10 + i), 7))
    const st = s.getState()
    expect(st.trades).toHaveLength(300)
    expect(st.trades[0]?.id).toBe(409)
    expect(st.tradeDrops).toBe(7)
    s.applyFrame({ ...trades([]), dropped: 0 })
    expect(s.getState()).toBe(st) // an empty frame does not churn state
  })

  it('emits mid ticks at most every 250 ms and keeps a bounded buffer', () => {
    const s = live()
    s.applyFrame(statusFrame(true))
    const seen: number[] = []
    s.on('mid', (t) => seen.push(t.t))
    for (const dt of [0, 100, 200, 260, 300, 520]) s.applyFrame(bookFrame({ ts_ms: 1000 + dt }))
    expect(seen).toEqual([1000, 1260, 1520])
    expect(s.mids).toHaveLength(3)
  })

  it('forwards heatmap columns and tracks invalid frames and server errors', () => {
    const s = live()
    const cols: number[] = []
    s.on('heat', (f) => cols.push(f.ts_ms))
    s.applyFrame(heatFrame(5, [[99, 1]], [[101, 1]]))
    expect(cols).toEqual([5])
    s.noteInvalidFrame()
    expect(s.getState().invalidFrames).toBe(1)
    s.applyFrame({ type: 'error', code: 'invalid_depth', message: 'depth must be <= 25' })
    expect(s.getState().serverError).toBe('invalid_depth: depth must be <= 25')
    s.applyFrame({ type: 'subscribed', channels: ['book'], depth: 5, interval_ms: 100 })
    expect(s.getState().serverError).toBeNull()
  })

  it('notifies subscribers and supports unsubscribe', () => {
    const s = live()
    const seen: MarketState[] = []
    const off = s.subscribe(() => seen.push(s.getState()))
    s.applyFrame(statusFrame(true))
    off()
    s.applyFrame(bookFrame())
    expect(seen).toHaveLength(1)
  })
})
