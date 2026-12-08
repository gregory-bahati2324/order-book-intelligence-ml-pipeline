import { CircleCheck, CircleSlash, LoaderCircle, WifiOff } from 'lucide-react'
import { useEffect, useState, type ReactNode } from 'react'
import { useMarket } from '@/context/MarketContext'
import { SYNC_LABEL } from '@/utils/format'

function useCountdown(until: number | null): number | null {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    if (until == null) return
    const id = setInterval(() => setNow(Date.now()), 250)
    return () => clearInterval(id)
  }, [until])
  return until == null ? null : Math.max(0, Math.ceil((until - now) / 1000))
}

/** Connection + order-book state in one place. Always icon + words, never colour alone. */
export function StatusPill() {
  const conn = useMarket((s) => s.connection)
  const sync = useMarket((s) => s.syncState)
  const valid = useMarket((s) => s.bookValid)
  const secs = useCountdown(conn.state === 'reconnecting' ? conn.nextRetryAt : null)

  let icon: ReactNode
  let text: string
  let tone = 'text-dim'
  if (conn.state === 'rejected') {
    icon = <CircleSlash size={14} aria-hidden />
    text = 'Rejected by server'
    tone = 'text-bad'
  } else if (conn.state === 'reconnecting') {
    icon = <WifiOff size={14} aria-hidden />
    text = `Reconnecting${secs != null ? ` in ${secs}s` : ''} (attempt ${conn.attempt})`
    tone = 'text-warn'
  } else if (conn.state !== 'open') {
    icon = <LoaderCircle size={14} className="breathe" aria-hidden />
    text = 'Connecting'
  } else if (valid) {
    icon = <CircleCheck size={14} aria-hidden />
    text = 'Live, book synchronized'
    tone = 'text-ok'
  } else {
    icon = <LoaderCircle size={14} className="breathe" aria-hidden />
    text = SYNC_LABEL[sync] ?? 'Waiting for data'
    tone = 'text-warn'
  }
  return (
    <div role="status" aria-live="polite" className={`inline-flex items-center gap-1.5 rounded border border-line-soft bg-water-0 px-2.5 py-1 text-sm ${tone}`} title={conn.lastError ?? undefined}>
      {icon}
      <span>{text}</span>
    </div>
  )
}
