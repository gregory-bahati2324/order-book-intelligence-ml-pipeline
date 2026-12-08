/** External store for one symbol's live market state.
 *
 *  React reads slices with `useSyncExternalStore` (see hooks/useMarket.ts) so a trades frame
 *  does not re-render the order book. Large incremental data (mid-price ticks, heatmap
 *  columns) live in plain mutable buffers with change events, outside React state.
 *
 *  VALIDITY RULE (mirrors the server): the UI never shows a book or analytics unless the
 *  connection is open AND the server says the book is valid. A disconnect or a
 *  `book_valid:false` status clears both immediately; stale numbers are never displayed.
 */
import type { ConnectionInfo } from '@/services/socket'
import type {
  AnalyticsFrame,
  BookFrame,
  HeatmapFrame,
  HelloFrame,
  ServerFrame,
  SyncState,
  Trade,
} from '@/types/market'

export interface MarketState {
  symbol: string
  connection: ConnectionInfo
  syncState: SyncState | 'unknown'
  bookValid: boolean
  book: BookFrame | null
  analytics: AnalyticsFrame | null
  trades: Trade[] // newest first
  tradeDrops: number
  lastFrameAt: number | null
  invalidFrames: number
  serverError: string | null
  limits: HelloFrame['limits'] | null
}

export interface MidTick {
  t: number // ms
  mid: number
  bid: number
  ask: number
}

type Listener = () => void
type StreamEvents = {
  mid: (tick: MidTick) => void
  trade: (trade: Trade) => void
  heat: (frame: HeatmapFrame) => void
  invalidate: () => void
}

const TRADE_CAP = 300
const MID_CAP = 7200
const MID_MIN_GAP_MS = 250

export const IDLE_CONNECTION: ConnectionInfo = {
  state: 'idle',
  attempt: 0,
  nextRetryAt: null,
  lastCloseCode: null,
  lastError: null,
  reconnects: 0,
}

export class MarketStore {
  private state: MarketState
  private listeners = new Set<Listener>()
  private handlers: { [K in keyof StreamEvents]: Set<StreamEvents[K]> } = {
    mid: new Set(),
    trade: new Set(),
    heat: new Set(),
    invalidate: new Set(),
  }
  /** Recent mid-price ticks (ring), for the price chart's live tail. */
  readonly mids: MidTick[] = []

  constructor(symbol: string) {
    this.state = {
      symbol: symbol.toUpperCase(),
      connection: IDLE_CONNECTION,
      syncState: 'unknown',
      bookValid: false,
      book: null,
      analytics: null,
      trades: [],
      tradeDrops: 0,
      lastFrameAt: null,
      invalidFrames: 0,
      serverError: null,
      limits: null,
    }
  }

  // ---------------------------------------------------------------- subscription

  subscribe = (l: Listener): (() => void) => {
    this.listeners.add(l)
    return () => this.listeners.delete(l)
  }

  getState = (): MarketState => this.state

  on<K extends keyof StreamEvents>(event: K, fn: StreamEvents[K]): () => void {
    ;(this.handlers[event] as Set<StreamEvents[K]>).add(fn)
    return () => (this.handlers[event] as Set<StreamEvents[K]>).delete(fn)
  }

  private emit<K extends keyof StreamEvents>(event: K, ...args: Parameters<StreamEvents[K]>): void {
    for (const fn of this.handlers[event] as Set<(...a: Parameters<StreamEvents[K]>) => void>) fn(...args)
  }

  private set(patch: Partial<MarketState>): void {
    this.state = { ...this.state, ...patch }
    for (const l of this.listeners) l()
  }

  // ----------------------------------------------------------------------- input

  setConnection(info: ConnectionInfo): void {
    const wasOpen = this.state.connection.state === 'open'
    const patch: Partial<MarketState> = { connection: info }
    if (info.state !== 'open') {
      // We cannot vouch for anything we are no longer receiving.
      patch.book = null
      patch.analytics = null
      patch.bookValid = false
      patch.syncState = info.state === 'idle' ? 'unknown' : this.state.syncState
      if (wasOpen) this.emit('invalidate')
    }
    this.set(patch)
  }

  noteInvalidFrame(): void {
    this.set({ invalidFrames: this.state.invalidFrames + 1 })
  }

  applyFrame(frame: ServerFrame, now: number = Date.now()): void {
    if ('symbol' in frame && typeof frame.symbol === 'string' && frame.symbol.toUpperCase() !== this.state.symbol) {
      return // a late frame from a previous subscription
    }
    switch (frame.type) {
      case 'hello':
        this.set({ limits: frame.limits, lastFrameAt: now })
        return
      case 'status': {
        const patch: Partial<MarketState> = {
          syncState: frame.sync_state,
          bookValid: frame.book_valid,
          lastFrameAt: now,
        }
        if (!frame.book_valid) {
          patch.book = null
          patch.analytics = null
          this.emit('invalidate')
        }
        this.set(patch)
        return
      }
      case 'book': {
        if (this.state.syncState !== 'unknown' && !this.state.bookValid) return // server promised not to send this
        this.set({ book: frame, bookValid: true, syncState: 'synced', lastFrameAt: now })
        if (frame.mid != null && frame.best_bid != null && frame.best_ask != null) this.pushMid(frame)
        return
      }
      case 'analytics':
        if (this.state.syncState !== 'unknown' && !this.state.bookValid) return
        this.set({ analytics: frame, lastFrameAt: now })
        return
      case 'trades': {
        if (frame.trades.length === 0 && frame.dropped === 0) return
        const merged = frame.trades.length ? [...[...frame.trades].reverse(), ...this.state.trades] : this.state.trades
        this.set({
          trades: merged.length > TRADE_CAP ? merged.slice(0, TRADE_CAP) : merged,
          tradeDrops: this.state.tradeDrops + frame.dropped,
          lastFrameAt: now,
        })
        for (const t of frame.trades) this.emit('trade', t)
        return
      }
      case 'heatmap':
        this.emit('heat', frame)
        this.set({ lastFrameAt: now })
        return
      case 'error':
        this.set({ serverError: `${frame.code}: ${frame.message}` })
        return
      case 'subscribed':
        this.set({ serverError: null })
        return
      default:
        return
    }
  }

  private pushMid(b: BookFrame): void {
    const last = this.mids[this.mids.length - 1]
    if (last && b.ts_ms - last.t < MID_MIN_GAP_MS) return
    const tick: MidTick = { t: b.ts_ms, mid: b.mid as number, bid: b.best_bid as number, ask: b.best_ask as number }
    this.mids.push(tick)
    if (this.mids.length > MID_CAP) this.mids.splice(0, this.mids.length - MID_CAP)
    this.emit('mid', tick)
  }
}
