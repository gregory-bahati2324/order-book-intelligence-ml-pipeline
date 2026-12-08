import type { AnalyticsFrame, BookFrame, HeatmapFrame, Level, StatusFrame } from '@/types/market'

/** Minimal controllable WebSocket. */
export class FakeWebSocket {
  static instances: FakeWebSocket[] = []
  static reset(): void {
    FakeWebSocket.instances = []
  }
  readyState = 0
  onopen: ((e?: unknown) => void) | null = null
  onmessage: ((e: { data: unknown }) => void) | null = null
  onclose: ((e: { code: number; reason: string }) => void) | null = null
  onerror: ((e?: unknown) => void) | null = null
  sent: unknown[] = []
  closedWith: { code?: number; reason?: string } | null = null
  constructor(public url: string) {
    FakeWebSocket.instances.push(this)
  }
  send(data: string): void {
    this.sent.push(JSON.parse(data))
  }
  close(code?: number, reason?: string): void {
    this.closedWith = { code, reason }
    this.readyState = 3
  }
  // --- test controls
  open(): void {
    this.readyState = 1
    this.onopen?.()
  }
  message(obj: unknown): void {
    this.onmessage?.({ data: typeof obj === 'string' ? obj : JSON.stringify(obj) })
  }
  serverClose(code = 1006, reason = ''): void {
    this.readyState = 3
    this.onclose?.({ code, reason })
  }
  static last(): FakeWebSocket {
    const w = FakeWebSocket.instances[FakeWebSocket.instances.length - 1]
    if (!w) throw new Error('no socket created')
    return w
  }
}

export const lv = (price: number, qty: number, cum: number, wall: 0 | 1 = 0): Level => [price, qty, cum, wall]

export function bookFrame(over: Partial<BookFrame> = {}): BookFrame {
  return {
    type: 'book',
    symbol: 'BTCUSDT',
    ts_ms: 1_700_000_000_000,
    seq: 1,
    last_update_id: 10,
    best_bid: 100,
    best_ask: 100.1,
    mid: 100.05,
    spread: 0.1,
    bids: [lv(100, 2, 2), lv(99.9, 3, 5, 1), lv(99.8, 1, 6)],
    asks: [lv(100.1, 1.5, 1.5), lv(100.2, 2.5, 4), lv(100.3, 8, 12, 1)],
    max_qty: 8,
    max_cum: 12,
    ...over,
  }
}

export function analyticsFrame(over: Partial<AnalyticsFrame> = {}): AnalyticsFrame {
  return {
    type: 'analytics',
    symbol: 'BTCUSDT',
    ts_ms: 1_700_000_000_000,
    seq: 1,
    features: {
      obi_1: 0.3, obi_5: 0.2, obi_10: 0.1, obi_20: -0.05, ofi_5000: 4.2, ofi_scaled_5000: 0.8,
      delta_5000: 1.25, delta_ratio_5000: 0.4, cvd: 12.5, microprice_dev: 0.02, spread_bps: 1.0,
      buy_vol_5000: 5, sell_vol_5000: 3.75, trades_5000: 12,
    },
    pressure: {
      direction: 'bullish', score: 0.42, strength: 0.42, quality: 0.8,
      labels: ['bullish', 'increasing_buying_pressure'],
      contributions: {
        book_depth: { value: 0.2, weight: 0.2, contribution: 0.04 },
        order_flow: { value: 0.66, weight: 0.3, contribution: 0.2 },
      },
      note: 'Uncalibrated rule-based score; not a probability or a trading signal.',
    },
    signals: { absorption: null, sweep: null, flags: [] },
    liquidity: {
      unusual: [], bid_walls: [], ask_walls: [], persistent_bid_walls: [], persistent_ask_walls: [],
      bid_concentration: { hhi: 0.2, top_share: 0.3, levels: 20 }, ask_concentration: null,
      bid_change: { added: 3, withdrawn: 1, executed: 0.5, net: 1.5 },
      ask_change: { added: 1, withdrawn: 2, executed: 0.2, net: -1.2 }, migration_bps: 0.4,
    },
    ...over,
  } as AnalyticsFrame
}

export const statusFrame = (valid: boolean, state: StatusFrame['sync_state'] = valid ? 'synced' : 'invalid'): StatusFrame => ({
  type: 'status', symbol: 'BTCUSDT', ts_ms: 1_700_000_000_000, seq: 1, sync_state: state, book_valid: valid,
})

export const heatFrame = (ts: number, bids: [number, number][], asks: [number, number][], mid = 100.5): HeatmapFrame => ({
  type: 'heatmap', symbol: 'BTCUSDT', ts_ms: ts, seq: 1, mid, bucket: 1, bids, asks, dropped: 0,
})
