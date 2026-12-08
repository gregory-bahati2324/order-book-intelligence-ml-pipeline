import { ArrowDown, ArrowUp } from 'lucide-react'
import { Panel } from '@/components/common/Panel'
import { Empty } from '@/components/common/Notice'
import { useMarket } from '@/context/MarketContext'
import { fmtPrice, fmtQty, fmtTime } from '@/utils/format'

export function TradeTape() {
  const trades = useMarket((s) => s.trades)
  const drops = useMarket((s) => s.tradeDrops)
  const open = useMarket((s) => s.connection.state === 'open')
  const rows = trades.slice(0, 14)
  return (
    <Panel
      title="Trades"
      actions={drops > 0 ? <span className="text-warn text-xs" title="The server dropped trades for this client because it could not keep up">{drops} dropped</span> : null}
      className="min-h-[200px]"
    >
      {!open ? (
        <Empty>Trades appear when the connection is live.</Empty>
      ) : rows.length === 0 ? (
        <Empty>Waiting for the next trade.</Empty>
      ) : (
        <ul aria-label="Recent aggressive trades" className="m-0 min-h-0 flex-1 list-none overflow-y-auto p-0">
          {rows.map((t) => (
            <li key={t.id} className="grid grid-cols-[auto_1fr_auto_auto] items-center gap-2 px-3 py-[3px]">
              {t.side === 'buy' ? <ArrowUp size={12} className="bid" aria-label="Aggressive buy" /> : <ArrowDown size={12} className="ask" aria-label="Aggressive sell" />}
              <span className={`num ${t.side === 'buy' ? 'bid' : 'ask'}`}>{fmtPrice(t.price)}</span>
              <span className="num text-right">{fmtQty(t.qty)}</span>
              <span className="num text-right text-dim">{fmtTime(t.ts_ms)}</span>
            </li>
          ))}
        </ul>
      )}
    </Panel>
  )
}
