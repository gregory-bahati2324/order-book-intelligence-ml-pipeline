import { Metric } from '@/components/common/Metric'
import { useMarket } from '@/context/MarketContext'
import { useGate } from '@/hooks/useGate'
import type { ModelsResponse } from '@/types/market'
import { fmtBps, fmtPrice, fmtSigned } from '@/utils/format'

const DIR_LABEL = { bullish: 'Buying', bearish: 'Selling', neutral: 'Balanced', unavailable: '—' } as const

export function StatStrip({ models }: { models: ModelsResponse | null }) {
  const gate = useGate()
  const book = useMarket((s) => s.book)
  const analytics = useMarket((s) => s.analytics)
  const lastTrade = useMarket((s) => s.trades[0])
  const f = analytics?.features
  const p = analytics?.pressure
  const ok = gate.ok
  const price = ok ? (lastTrade?.price ?? book?.mid ?? null) : null
  const spreadBps = ok && book?.spread != null && book.mid ? (book.spread / book.mid) * 1e4 : null
  const dash = '—'
  const dir = p && ok ? p.direction : 'unavailable'
  const modelText = !models ? 'Checking' : models.models.length === 0 ? 'None registered' : `${models.models.length} registered`

  return (
    <dl className="m-0 grid grid-cols-2 gap-x-6 gap-y-2 border-b border-line-soft px-4 py-3 sm:grid-cols-4 lg:grid-cols-[minmax(0,1.5fr)_repeat(8,minmax(0,1fr))] lg:items-end" aria-label="Market summary">
      <div className="col-span-2 sm:col-span-4 lg:col-span-1">
        <Metric label={lastTrade && ok ? 'Last trade' : 'Mid price'} size="lg">{fmtPrice(price, 1)}</Metric>
      </div>
      <Metric label="Best bid"><span className="bid">{ok ? fmtPrice(book?.best_bid, 1) : dash}</span></Metric>
      <Metric label="Best ask"><span className="ask">{ok ? fmtPrice(book?.best_ask, 1) : dash}</span></Metric>
      <Metric label="Spread" hint="Ask minus bid">{ok ? `${fmtPrice(book?.spread, 2)}` : dash}<span className="ml-1 text-xs text-dim">{ok ? fmtBps(spreadBps, 2) : ''}</span></Metric>
      <Metric label="Mid">{ok ? fmtPrice(book?.mid, 2) : dash}</Metric>
      <Metric label="Imbalance, 5 levels" hint="(bid size minus ask size) / total, top 5 levels. Positive means more displayed bids.">{ok ? fmtSigned(f?.obi_5 ?? null, 2) : dash}</Metric>
      <Metric label="Trade delta, 5s" hint="Aggressive buy volume minus aggressive sell volume over 5 seconds">{ok ? fmtSigned(f?.delta_5000 ?? null, 2) : dash}</Metric>
      <Metric label="Market pressure" hint="Uncalibrated rule-based score, not a probability or a signal">
        <span className={dir === 'bullish' ? 'bid' : dir === 'bearish' ? 'ask' : ''}>{DIR_LABEL[dir]}</span>
        {p && ok && dir !== 'unavailable' ? <span className="ml-1 text-xs text-dim">{fmtSigned(p.score, 2)}</span> : null}
      </Metric>
      <Metric label="Model" hint="Prediction models are experimental">{modelText}</Metric>
    </dl>
  )
}
