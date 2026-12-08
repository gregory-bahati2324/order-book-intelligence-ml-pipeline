/** Runtime validation of server frames. Anything malformed is rejected (returns null) rather
 *  than half-trusted: the UI must never render a partially valid book. */
import type { ServerFrame } from '@/types/market'

type Obj = Record<string, unknown>

const isObj = (v: unknown): v is Obj => typeof v === 'object' && v !== null && !Array.isArray(v)
const isNum = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v)
const isNumOrNull = (v: unknown): boolean => v === null || isNum(v)
const isLevels = (v: unknown, width: number): boolean =>
  Array.isArray(v) && v.every((l) => Array.isArray(l) && l.length >= width && l.slice(0, width).every(isNum))

const SYNC = new Set(['disconnected', 'buffering', 'syncing', 'synced', 'invalid'])

function validBook(m: Obj): boolean {
  return (
    isNum(m.ts_ms) &&
    isNum(m.seq) &&
    isLevels(m.bids, 4) &&
    isLevels(m.asks, 4) &&
    isNumOrNull(m.mid) &&
    isNumOrNull(m.best_bid) &&
    isNumOrNull(m.best_ask) &&
    isNumOrNull(m.spread) &&
    isNum(m.max_qty) &&
    isNum(m.max_cum)
  )
}

function validAnalytics(m: Obj): boolean {
  const p = m.pressure
  return (
    isNum(m.ts_ms) &&
    isObj(m.features) &&
    isObj(p) &&
    typeof p.direction === 'string' &&
    isNum(p.score) &&
    isObj(m.signals)
  )
}

function validTrades(m: Obj): boolean {
  return (
    Array.isArray(m.trades) &&
    isNum(m.dropped) &&
    m.trades.every(
      (t) =>
        isObj(t) &&
        isNum(t.id) &&
        isNum(t.price) &&
        isNum(t.qty) &&
        isNum(t.ts_ms) &&
        (t.side === 'buy' || t.side === 'sell'),
    )
  )
}

export function parseFrame(raw: unknown): ServerFrame | null {
  if (typeof raw !== 'string') return null
  let m: unknown
  try {
    m = JSON.parse(raw)
  } catch {
    return null
  }
  if (!isObj(m) || typeof m.type !== 'string') return null
  const ok = (cond: boolean): ServerFrame | null => (cond ? (m as unknown as ServerFrame) : null)
  switch (m.type) {
    case 'book':
      return ok(validBook(m))
    case 'analytics':
      return ok(validAnalytics(m))
    case 'status':
      return ok(
        typeof m.sync_state === 'string' && SYNC.has(m.sync_state) && typeof m.book_valid === 'boolean' && isNum(m.ts_ms),
      )
    case 'trades':
      return ok(validTrades(m))
    case 'heatmap':
      return ok(isNum(m.ts_ms) && isNum(m.mid) && isNum(m.bucket) && m.bucket > 0 && isLevels(m.bids, 2) && isLevels(m.asks, 2))
    case 'hello':
    case 'subscribed':
    case 'unsubscribed':
    case 'pong':
      return m as unknown as ServerFrame
    case 'error':
      return ok(typeof m.code === 'string' && typeof m.message === 'string')
    default:
      return null
  }
}
