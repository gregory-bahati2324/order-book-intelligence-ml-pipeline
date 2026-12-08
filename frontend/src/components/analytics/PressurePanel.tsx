import { Minus, TrendingDown, TrendingUp } from 'lucide-react'
import { Bar, BarChart, CartesianGrid, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'
import { Panel } from '@/components/common/Panel'
import { GROUP_TEXT, HIDDEN_LABELS, LABEL_TEXT } from '@/components/analytics/labels'
import { useMarket } from '@/context/MarketContext'
import { useGate } from '@/hooks/useGate'
import { fmtPct, fmtSigned } from '@/utils/format'

function Meter({ label, value, hint }: { label: string; value: number; hint: string }) {
  return (
    <div title={hint}>
      <div className="flex justify-between text-xs text-dim">
        <span>{label}</span>
        <span className="num text-ink">{fmtPct(value)}</span>
      </div>
      <div className="mt-1 h-1.5 rounded-sm bg-water-0">
        <div className="h-full rounded-sm bg-dim" style={{ width: `${Math.round(Math.min(1, Math.max(0, value)) * 100)}%` }} />
      </div>
    </div>
  )
}

export function PressurePanel() {
  const gate = useGate()
  const p = useMarket((s) => s.analytics?.pressure)
  const dir = p?.direction ?? 'unavailable'
  const Icon = dir === 'bullish' ? TrendingUp : dir === 'bearish' ? TrendingDown : Minus
  const heading = dir === 'bullish' ? 'Buying pressure' : dir === 'bearish' ? 'Selling pressure' : dir === 'neutral' ? 'Balanced' : 'Not available'
  const tone = dir === 'bullish' ? 'text-bid' : dir === 'bearish' ? 'text-ask' : 'text-ink'
  const pos = p ? Math.max(0, p.score) * 50 : 0
  const neg = p ? Math.max(0, -p.score) * 50 : 0
  const data = p
    ? Object.entries(p.contributions).map(([k, c]) => ({
        name: GROUP_TEXT[k] ?? k,
        value: Number(c.value.toFixed(3)),
        weight: c.weight,
        contribution: c.contribution,
        fill: c.value >= 0 ? 'var(--bid)' : 'var(--ask)',
      }))
    : []
  const chips = (p?.labels ?? []).filter((l) => !HIDDEN_LABELS.has(l))

  return (
    <Panel title="Market pressure" gate={gate}>
      <div className="space-y-3 p-3">
        <div className="flex items-center gap-2.5">
          <Icon size={22} className={tone} aria-hidden />
          <div>
            <p className={`text-[18px] font-semibold leading-6 ${tone}`}>{heading}</p>
            <p className="text-xs text-dim">Score <span className="num text-ink">{p ? fmtSigned(p.score, 2) : '—'}</span> on a scale from −1 to +1</p>
          </div>
        </div>
        <div className="relative h-2 rounded-sm bg-water-0" role="img" aria-label={p ? `Pressure score ${fmtSigned(p.score, 2)}` : 'No pressure score'}>
          <div className="absolute inset-y-0 left-1/2 w-px bg-line" />
          <div className="absolute inset-y-0 rounded-sm bg-ask" style={{ right: '50%', width: `${neg}%` }} />
          <div className="absolute inset-y-0 rounded-sm bg-bid" style={{ left: '50%', width: `${pos}%` }} />
        </div>
        <div className="grid grid-cols-2 gap-4">
          <Meter label="Strength" value={p?.strength ?? 0} hint="Absolute size of the score" />
          <Meter label="Data quality" value={p?.quality ?? 0} hint="Completeness of inputs x agreement between them, reduced when the spread is unusually wide. A heuristic, not a calibrated confidence." />
        </div>
        {chips.length > 0 && (
          <ul className="m-0 flex list-none flex-wrap gap-1.5 p-0" aria-label="Signals">
            {chips.map((c) => (
              <li key={c} className="rounded border border-line px-2 py-0.5 text-xs">{LABEL_TEXT[c] ?? c.replaceAll('_', ' ')}</li>
            ))}
          </ul>
        )}
        <div>
          <p className="mb-1 text-xs text-dim">What is driving the score</p>
          <div className="h-[150px]" role="img" aria-label="Contribution of each signal group to the pressure score">
            <ResponsiveContainer width="100%" height="100%">
              <BarChart data={data} layout="vertical" margin={{ top: 2, right: 8, bottom: 2, left: 0 }}>
                <CartesianGrid horizontal={false} stroke="var(--line-soft)" />
                <XAxis type="number" domain={[-1, 1]} ticks={[-1, 0, 1]} tick={{ fill: 'var(--dim)', fontSize: 11 }} stroke="var(--line)" />
                <YAxis type="category" dataKey="name" width={86} interval={0} tick={{ fill: 'var(--dim)', fontSize: 11 }} stroke="var(--line)" />
                <ReferenceLine x={0} stroke="var(--dim)" />
                <Tooltip
                  cursor={{ fill: 'var(--water-2)' }}
                  contentStyle={{ background: 'var(--water-1)', border: '1px solid var(--line)', borderRadius: 4, fontSize: 12 }}
                  formatter={(v, _n, item) => [`${fmtSigned(Number(v), 2)} (weight ${fmtPct(item.payload.weight)})`, 'Signal']}
                />
                <Bar dataKey="value" isAnimationActive={false} barSize={10} />
              </BarChart>
            </ResponsiveContainer>
          </div>
        </div>
        <p className="text-xs text-faint">{p?.note ?? 'Uncalibrated rule-based score; not a probability or a trading signal.'}</p>
      </div>
    </Panel>
  )
}
