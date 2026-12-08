import { Bar, BarChart, CartesianGrid, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'
import { Panel } from '@/components/common/Panel'
import { useMarket } from '@/context/MarketContext'
import { useGate } from '@/hooks/useGate'
import { fmtBps, fmtPrice, fmtQty, fmtSigned } from '@/utils/format'

const WINDOWS = [
  { ms: 1000, label: '1s' },
  { ms: 5000, label: '5s' },
  { ms: 30000, label: '30s' },
] as const

function Row({ label, hint, children }: { label: string; hint?: string; children: React.ReactNode }) {
  return (
    <div className="flex items-baseline justify-between gap-3 py-[3px]" title={hint}>
      <dt className="text-dim">{label}</dt>
      <dd className="m-0 num text-right">{children}</dd>
    </div>
  )
}

export function FlowPanel() {
  const gate = useGate()
  const f = useMarket((s) => s.analytics?.features)
  const g = (k: string): number | null => f?.[k] ?? null
  const obi = [1, 5, 10, 20].map((n) => {
    const v = g(`obi_${n}`)
    return { name: `${n} ${n === 1 ? 'level' : 'levels'}`, value: v ?? 0, fill: (v ?? 0) >= 0 ? 'var(--bid)' : 'var(--ask)' }
  })
  return (
    <Panel title="Imbalance and flow" gate={gate}>
      <div className="space-y-3 p-3">
        <div>
          <p className="mb-1 text-xs text-dim">Displayed size imbalance (positive means more bids)</p>
          <div className="h-[112px]" role="img" aria-label="Order book imbalance at 1, 5, 10 and 20 levels">
            <ResponsiveContainer width="100%" height="100%">
              <BarChart data={obi} margin={{ top: 4, right: 8, bottom: 0, left: -18 }}>
                <CartesianGrid vertical={false} stroke="var(--line-soft)" />
                <XAxis dataKey="name" tick={{ fill: 'var(--dim)', fontSize: 11 }} stroke="var(--line)" />
                <YAxis domain={[-1, 1]} ticks={[-1, 0, 1]} tick={{ fill: 'var(--dim)', fontSize: 11 }} stroke="var(--line)" />
                <ReferenceLine y={0} stroke="var(--dim)" />
                <Tooltip cursor={{ fill: 'var(--water-2)' }} contentStyle={{ background: 'var(--water-1)', border: '1px solid var(--line)', borderRadius: 4, fontSize: 12 }} formatter={(v) => [fmtSigned(Number(v), 3), 'Imbalance']} />
                <Bar dataKey="value" isAnimationActive={false} barSize={22} />
              </BarChart>
            </ResponsiveContainer>
          </div>
        </div>
        <dl className="m-0 divide-y divide-line-soft">
          <div className="pb-1.5">
            <p className="text-xs text-dim">Order flow imbalance (changes at the best quotes)</p>
            {WINDOWS.map((w) => (
              <Row key={w.ms} label={`Last ${w.label}`} hint="Net change in displayed size at the touch. Divided by average depth in brackets.">
                {fmtSigned(g(`ofi_${w.ms}`), 2)} <span className="text-dim">({fmtSigned(g(`ofi_scaled_${w.ms}`), 2)})</span>
              </Row>
            ))}
          </div>
          <div className="py-1.5">
            <p className="text-xs text-dim">Trade delta (aggressive buys minus sells)</p>
            {WINDOWS.map((w) => (
              <Row key={w.ms} label={`Last ${w.label}`}>
                {fmtSigned(g(`delta_${w.ms}`), 3)} <span className="text-dim">({fmtSigned(g(`delta_ratio_${w.ms}`), 2)})</span>
              </Row>
            ))}
            <Row label="Buy / sell volume, 5s">
              <span className="bid">{fmtQty(g('buy_vol_5000'))}</span> / <span className="ask">{fmtQty(g('sell_vol_5000'))}</span>
            </Row>
            <Row label="Cumulative delta" hint="Running total since the service started">{fmtSigned(g('cvd'), 3)}</Row>
          </div>
          <div className="pt-1.5">
            <Row label="Microprice minus mid" hint="Equals half the spread times the top-level imbalance, so it carries no extra information beyond it.">
              {fmtSigned(g('microprice_dev'), 3)}
            </Row>
            <Row label="Depth-weighted microprice (5 levels)">{fmtPrice(g('microprice_depth5'), 2)}</Row>
            <Row label="Spread">{fmtBps(g('spread_bps'), 2)}</Row>
            <Row label="Events per second (book / trades)">
              {fmtQty(g('book_events_per_s'))} / {fmtQty(g('trades_per_s'))}
            </Row>
          </div>
        </dl>
      </div>
    </Panel>
  )
}
