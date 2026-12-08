import { memo } from 'react'
import { Panel } from '@/components/common/Panel'
import { useSettings } from '@/context/SettingsContext'
import { useMarket } from '@/context/MarketContext'
import { useGate } from '@/hooks/useGate'
import { fmtBps, fmtPrice, fmtQty } from '@/utils/format'
import type { Level } from '@/types/market'

const Row = memo(function Row({ level, side, maxCum }: { level: Level; side: 'bid' | 'ask'; maxCum: number }) {
  const [price, qty, cum, wall] = level
  const w = maxCum > 0 ? Math.min(100, (cum / maxCum) * 100) : 0
  const color = side === 'bid' ? 'var(--bid)' : 'var(--ask)'
  return (
    <div role="row" className="relative grid grid-cols-[1.25fr_1fr_1fr] items-center gap-2 px-3 py-[3px] leading-tight" style={wall ? { background: `color-mix(in srgb, ${color} 10%, transparent)` } : undefined}>
      <div aria-hidden className="absolute inset-y-0 right-0 origin-right" style={{ width: `${w}%`, background: `color-mix(in srgb, ${color} ${wall ? 28 : 16}%, transparent)` }} />
      <span role="cell" className={`relative num ${side === 'bid' ? 'bid' : 'ask'}`}>{fmtPrice(price)}</span>
      <span role="cell" className="relative num text-right">
        {wall ? <span className="mr-1.5 inline-block h-2 w-2 rotate-45 border align-middle" style={{ borderColor: color }} title="Large level: at least 3x the median size of nearby levels" aria-label="Large level" role="img" /> : null}
        {fmtQty(qty)}
      </span>
      <span role="cell" className="relative num text-right text-dim">{fmtQty(cum)}</span>
    </div>
  )
})

export function OrderBookLadder() {
  const gate = useGate()
  const book = useMarket((s) => s.book)
  const { settings, setDepth } = useSettings()
  const depth = settings.depth
  const asks = book ? book.asks.slice(0, depth) : []
  const bids = book ? book.bids.slice(0, depth) : []
  const maxCum = Math.max(asks.at(-1)?.[2] ?? 0, bids.at(-1)?.[2] ?? 0)
  const spreadBps = book?.spread != null && book.mid ? (book.spread / book.mid) * 1e4 : null

  return (
    <Panel
      title="Order book"
      gate={gate}
      className="min-h-[320px]"
      actions={
        <label className="flex items-center gap-1.5 text-dim">
          <span>Levels</span>
          <select className="ctl" value={depth} onChange={(e) => setDepth(Number(e.target.value))} aria-label="Levels per side">
            {[8, 10, 14, 20, 25].map((n) => (
              <option key={n} value={n}>{n}</option>
            ))}
          </select>
        </label>
      }
    >
      <div role="table" aria-label="Order book levels" className="flex min-h-0 flex-1 flex-col overflow-hidden">
        <div role="row" className="grid grid-cols-[1.25fr_1fr_1fr] gap-2 border-b border-line-soft px-3 py-1.5 text-xs text-dim">
          <span role="columnheader">Price</span>
          <span role="columnheader" className="text-right">Size</span>
          <span role="columnheader" className="text-right">Cumulative</span>
        </div>
        <div className="flex min-h-0 flex-1 flex-col justify-end overflow-hidden" role="rowgroup" aria-label="Asks">
          {[...asks].reverse().map((l) => (
            <Row key={l[0]} level={l} side="ask" maxCum={maxCum} />
          ))}
        </div>
        <div role="row" className="flex items-baseline justify-between border-y border-line px-3 py-1.5 bg-water-0">
          <span role="cell" className="text-base font-semibold num">{fmtPrice(book?.mid ?? null, 2)}</span>
          <span role="cell" className="text-dim num">
            spread {fmtPrice(book?.spread ?? null, 2)} ({fmtBps(spreadBps, 2)})
          </span>
        </div>
        <div className="min-h-0 flex-1 overflow-hidden" role="rowgroup" aria-label="Bids">
          {bids.map((l) => (
            <Row key={l[0]} level={l} side="bid" maxCum={maxCum} />
          ))}
        </div>
      </div>
    </Panel>
  )
}
