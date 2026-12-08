import { useMarket } from '@/context/MarketContext'
import { SYNC_LABEL } from '@/utils/format'

export interface Gate {
  ok: boolean
  /** plain-language reason when not ok */
  reason: string
}

/** Whether live data may be shown. Mirrors the server rule: open connection AND a valid book. */
export function useGate(): Gate {
  const conn = useMarket((s) => s.connection)
  const valid = useMarket((s) => s.bookValid)
  const sync = useMarket((s) => s.syncState)
  if (conn.state === 'rejected') return { ok: false, reason: conn.lastError ? `Server rejected the connection: ${conn.lastError}` : 'Server rejected the connection' }
  if (conn.state === 'reconnecting') return { ok: false, reason: 'Connection lost. Reconnecting' }
  if (conn.state === 'connecting' || conn.state === 'idle') return { ok: false, reason: 'Connecting to the server' }
  if (conn.state === 'closed') return { ok: false, reason: 'Disconnected' }
  if (!valid) return { ok: false, reason: `${SYNC_LABEL[sync] ?? 'Waiting for data'}: the order book is not valid yet` }
  return { ok: true, reason: '' }
}
