/** Wire types for the backend REST API and WebSocket protocol (see docs/API.md). */

export type SyncState = 'disconnected' | 'buffering' | 'syncing' | 'synced' | 'invalid'
export type Side = 'buy' | 'sell'
export type Channel = 'book' | 'analytics' | 'trades' | 'status' | 'heatmap'
export type Direction = 'bullish' | 'bearish' | 'neutral' | 'unavailable'

/** [price, qty, cumulative qty, is_wall (0/1)] */
export type Level = [number, number, number, number]

export interface BookFrame {
  type: 'book'
  symbol: string
  ts_ms: number
  seq: number
  last_update_id: number | null
  best_bid: number | null
  best_ask: number | null
  mid: number | null
  spread: number | null
  bids: Level[]
  asks: Level[]
  max_qty: number
  max_cum: number
}

export interface Contribution {
  value: number
  weight: number
  contribution: number
}

export interface Pressure {
  direction: Direction
  score: number
  strength: number
  quality: number
  labels: string[]
  contributions: Record<string, Contribution>
  note: string
}

export interface AbsorptionSignal {
  side: 'ask_absorption' | 'bid_absorption'
  score: number
  dominance: number
  volume_multiple: number
  signed_move_bps: number
  book_confirmation: boolean | null
}

export interface SweepSignal {
  side: 'buy_sweep' | 'sell_sweep'
  score: number
  levels_consumed: number
  move_bps: number
  volume_multiple: number
}

export interface Wall {
  price: number
  qty: number
  ratio: number
  distance_bps: number
}

export interface SideChange {
  added: number
  withdrawn: number
  executed: number
  net: number
}

export interface LiquidityDetail {
  unusual: string[]
  bid_walls: Wall[]
  ask_walls: Wall[]
  persistent_bid_walls: Wall[]
  persistent_ask_walls: Wall[]
  bid_concentration: { hhi: number; top_share: number; levels: number } | null
  ask_concentration: { hhi: number; top_share: number; levels: number } | null
  bid_change: SideChange | null
  ask_change: SideChange | null
  migration_bps: number | null
}

export type Features = Record<string, number | null>

export interface AnalyticsFrame {
  type: 'analytics'
  symbol: string
  ts_ms: number
  seq: number
  features: Features
  pressure: Pressure
  signals: {
    absorption: AbsorptionSignal | null
    sweep: SweepSignal | null
    flags: string[]
  }
  liquidity: LiquidityDetail | null
}

export interface StatusFrame {
  type: 'status'
  symbol: string
  ts_ms: number
  seq: number
  sync_state: SyncState
  book_valid: boolean
  analytics_dropped?: number
}

export interface Trade {
  id: number
  price: number
  qty: number
  side: Side
  ts_ms: number
}

export interface TradesFrame {
  type: 'trades'
  symbol: string
  trades: Trade[]
  dropped: number
}

/** One heatmap column: displayed qty summed per price bucket (lower bound). */
export interface HeatmapFrame {
  type: 'heatmap'
  symbol: string
  ts_ms: number
  seq: number
  mid: number
  bucket: number
  bids: [number, number][]
  asks: [number, number][]
  dropped: number
}

export interface HelloFrame {
  type: 'hello'
  symbol: string
  server_time_ms: number
  channels: Channel[]
  limits: { max_depth: number; min_interval_ms: number; max_inbound_per_s: number }
  notice: string
}

export interface SubscribedFrame {
  type: 'subscribed'
  channels: Channel[]
  depth: number
  interval_ms: number
}

export interface ControlFrame {
  type: 'unsubscribed' | 'pong'
}

export interface ErrorFrame {
  type: 'error'
  code: string
  message: string
}

export type ServerFrame =
  | BookFrame
  | AnalyticsFrame
  | StatusFrame
  | TradesFrame
  | HeatmapFrame
  | HelloFrame
  | SubscribedFrame
  | ControlFrame
  | ErrorFrame

// ---- REST ----------------------------------------------------------------

export interface SymbolInfo {
  symbol: string
  sync_state: SyncState
  book_valid: boolean
  ws_connected: boolean
}

export interface SymbolsResponse {
  exchange: string
  data_source: 'live' | 'simulated' | string
  symbols: SymbolInfo[]
}

export interface Candle {
  t: number
  open: number
  high: number
  low: number
  close: number
  volume: number
  buy_volume: number
  sell_volume: number
  trades: number
}

export interface MidPoint {
  t: number
  mid: number
  best_bid: number
  best_ask: number
  avg_spread: number
  samples: number
}

export interface HistoryResponse<T> {
  symbol: string
  kind: 'candles' | 'mid' | 'trades'
  start_ms: number
  end_ms: number
  count: number
  truncated: boolean
  data: T[]
}

export interface HeatmapResponse {
  symbol: string
  start_ms: number
  end_ms: number
  interval_s: number
  merge: number
  cells: number
  bucket_size: number | null
  times: number[]
  prices: number[]
  mid: [number, number][]
  bid: [number, number, number][]
  ask: [number, number, number][]
}

export interface ModelInfo {
  version: string
  architecture?: string
  horizon_s?: number
  metrics?: Record<string, number>
  [key: string]: unknown
}

export interface ModelsResponse {
  models: ModelInfo[]
  status: string
  disclaimer: string
}

export interface HealthResponse {
  status: 'ok' | 'degraded'
  issues: string[]
  uptime_s: number
  symbols: Record<
    string,
    {
      sync_state: SyncState
      book_valid: boolean
      ws_connected: boolean
      ws_reconnects: number
      resyncs: number
      msg_per_s: number
    }
  >
}
