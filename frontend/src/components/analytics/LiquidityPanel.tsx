import { Panel } from '@/components/common/Panel'
import { LABEL_TEXT } from '@/components/analytics/labels'
import { useMarket } from '@/context/MarketContext'
import { useGate } from '@/hooks/useGate'
import { fmtBps, fmtPrice, fmtQty, fmtSigned } from '@/utils/format'
import type { Wall } from '@/types/market'

function Walls({ side, walls }: { side: 'bid' | 'ask'; walls: Wall[] }) {
  if (walls.length === 0) return null
  return (
    <>
      {walls.slice(0, 4).map((w) => (
        <li key={`${side}${w.price}`} className="flex items-baseline justify-between gap-2 py-[2px]">
          <span className={side === 'bid' ? 'bid' : 'ask'}>{side === 'bid' ? 'Bid' : 'Ask'} {fmtPrice(w.price)}</span>
          <span className="num text-dim">{fmtQty(w.qty)} ({w.ratio.toFixed(1)}x typical, {fmtBps(w.distance_bps, 1)} away)</span>
        </li>
      ))}
    </>
  )
}

export function LiquidityPanel() {
  const gate = useGate()
  const a = useMarket((s) => s.analytics)
  const liq = a?.liquidity
  const f = a?.features
  const abs = a?.signals.absorption
  const sweep = a?.signals.sweep
  const g = (k: string) => f?.[k] ?? null
  const walls = [...(liq?.persistent_bid_walls ?? []), ...(liq?.persistent_ask_walls ?? [])]
  return (
    <Panel title="Liquidity events" gate={gate}>
      <div className="space-y-3 p-3">
        <p className="text-xs text-faint">Displayed liquidity only. Resting orders can be cancelled or never intended to trade; this is not executed volume.</p>
        <table className="w-full border-collapse text-sm">
          <caption className="mb-1 text-left text-xs text-dim">Last 5 seconds, per side</caption>
          <thead>
            <tr className="text-xs text-dim">
              <th scope="col" className="py-1 text-left font-normal">Side</th>
              <th scope="col" className="text-right font-normal">Added</th>
              <th scope="col" className="text-right font-normal">Withdrawn</th>
              <th scope="col" className="text-right font-normal" title="Estimated: a decrease at a price where aggressive trades printed">Traded</th>
            </tr>
          </thead>
          <tbody>
            {(['bid', 'ask'] as const).map((s) => (
              <tr key={s} className="border-t border-line-soft">
                <th scope="row" className={`py-1 text-left font-normal ${s === 'bid' ? 'bid' : 'ask'}`}>{s === 'bid' ? 'Bids' : 'Asks'}</th>
                <td className="num text-right text-add">{fmtQty(g(`liq_${s}_added_5000`))}</td>
                <td className="num text-right text-remove">{fmtQty(g(`liq_${s}_withdrawn_5000`))}</td>
                <td className="num text-right">{fmtQty(g(`liq_${s}_executed_5000`))}</td>
              </tr>
            ))}
          </tbody>
        </table>
        <dl className="m-0 text-sm">
          <div className="flex justify-between py-[2px]"><dt className="text-dim">Liquidity drift</dt><dd className="m-0 num" title="Shift of the displayed-size center of mass relative to the mid price">{fmtSigned(liq?.migration_bps ?? null, 2)} bps</dd></div>
          <div className="flex justify-between py-[2px]"><dt className="text-dim">Concentration (bids / asks)</dt><dd className="m-0 num" title="Herfindahl index of size across the top 20 levels: 0.05 is perfectly even, 1.0 is one level">{liq?.bid_concentration ? liq.bid_concentration.hhi.toFixed(2) : '—'} / {liq?.ask_concentration ? liq.ask_concentration.hhi.toFixed(2) : '—'}</dd></div>
        </dl>
        <div>
          <p className="mb-0.5 text-xs text-dim">Large resting levels that have persisted</p>
          {walls.length === 0 ? <p className="text-sm text-dim">None at the moment.</p> : (
            <ul className="m-0 list-none p-0 text-sm">
              <Walls side="bid" walls={liq?.persistent_bid_walls ?? []} />
              <Walls side="ask" walls={liq?.persistent_ask_walls ?? []} />
            </ul>
          )}
        </div>
        <div>
          <p className="mb-0.5 text-xs text-dim">Event detection (heuristic)</p>
          <ul className="m-0 list-none space-y-1 p-0 text-sm">
            {abs && <li><strong className="font-semibold">{LABEL_TEXT[abs.side]}</strong> <span className="text-dim">score {abs.score.toFixed(2)}, {abs.volume_multiple.toFixed(1)}x usual volume, price moved {fmtSigned(abs.signed_move_bps, 2)} bps{abs.book_confirmation === true ? ', passive size held' : abs.book_confirmation === false ? ', passive size shrinking' : ''}</span></li>}
            {sweep && <li><strong className="font-semibold">{LABEL_TEXT[sweep.side]}</strong> <span className="text-dim">score {sweep.score.toFixed(2)}, {sweep.levels_consumed} levels, {fmtSigned(sweep.move_bps, 1)} bps</span></li>}
            {(liq?.unusual ?? []).map((u) => <li key={u}><strong className="font-semibold">{LABEL_TEXT[u] ?? u}</strong></li>)}
            {!abs && !sweep && (liq?.unusual.length ?? 0) === 0 && <li className="text-dim">Nothing unusual detected.</li>}
          </ul>
        </div>
      </div>
    </Panel>
  )
}
