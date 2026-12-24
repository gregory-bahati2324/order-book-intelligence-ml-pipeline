import { useState } from 'react'
import { CartesianGrid, Line, LineChart, ResponsiveContainer, Scatter, ScatterChart, Tooltip, XAxis, YAxis } from 'recharts'
import { useAsync } from '@/hooks/useAsync'

const API = `${(import.meta.env.VITE_API_BASE as string | undefined) ?? ''}/api/v1/strategy-lab`

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(API + path, init)
  const body = (await res.json()) as unknown
  if (!res.ok) throw new Error(JSON.stringify((body as { detail?: unknown }).detail ?? res.status))
  return body as T
}

type Row = Record<string, string | number | null>
interface Run { summary: Row[]; splits: Record<string, Row[]>; equity: Record<string, [number, number][]>; prices: [number, number][]; stats: Row }
interface Trade { signal_id: number; strategy: string; horizon_s: number; side: number; entry_ns: number; exit_ns: number; entry_price: number; exit_price: number; gross: number; fees: number | null; net: number | null; slippage: number; mae: number; mfe: number }

const RULES: Record<string, string> = {
  E001: 'OBI = (B − A) / (B + A) over the top N levels. Long if ≥ threshold, short if ≤ −threshold, for persist_ms.',
  E002: 'e = ΔW − ΔV at the best bid and ask; window sum divided by average best depth. Entry beyond ±threshold.',
  E003: 'z(m) = level-m OFI / average depth; score = Σ exp(−decay·(m−1))·z(m) / Σ weights. Needs min agreeing levels.',
  E004: 'deviation = (depth-weighted microprice − mid) / mid × 10⁴ bps. Entry beyond ±threshold.',
  E005: '(buy − sell) / (buy + sell) aggressive volume, with minimum volume.',
  E006: 'Absorption, then price moving away from the absorbed side.',
  E007: 'Sweep matched by trades, held, with continued flow and little refill.',
  E008: 'Sweep that fades: liquidity returns and price retraces.',
  E009: 'Persistent wall is hit, survives or refills, and price bounces.',
  MOM: 'Baseline: recent mid change beyond threshold.',
  RAND: 'Baseline: seeded random side and time.',
}
const COLORS = ['#4cc9f0', '#f72585', '#80ed99', '#ffd166', '#b388ff', '#ff9f1c', '#2ec4b6', '#e5e5e5', '#ef476f', '#8d99ae', '#a47148']
const COLS = ['strategy', 'horizon_s', 'trades', 'net', 'gross', 'expectancy', 'win_rate', 'profit_factor', 'max_drawdown', 'signals_measured', 'mean_forward_bps', 'median_forward_bps', 'long_forward_bps', 'short_forward_bps', 'direction_hit_rate']
const show = (v: unknown) => (v === null || v === undefined ? '—' : typeof v === 'number' ? Number(v.toFixed(5)).toString() : String(v))
const time = (ns: number) => new Date(ns / 1e6).toISOString().slice(5, 19).replace('T', ' ')

function flatten(o: object, prefix = ''): Row[] {
  return Object.entries(o).flatMap(([k, v]) =>
    k === 'forward_bps' ? [] : v && typeof v === 'object' && !Array.isArray(v)
      ? flatten(v, `${prefix}${k}.`)
      : [{ field: prefix + k, value: Array.isArray(v) ? v.map(show).join(', ') : k === 'time_ns' ? time(v as number) : show(v) }])
}

function Table({ cols, rows, onSort, onPick }: { cols: string[]; rows: Row[]; onSort?: (c: string) => void; onPick?: (i: number) => void }) {
  if (!rows.length) return <p className="text-faint">No rows.</p>
  return (
    <div className="max-h-96 overflow-auto">
      <table className="w-full text-left text-xs">
        <thead><tr>{cols.map((c) => <th key={c} className="p-1"><button type="button" onClick={() => onSort?.(c)}>{c}</button></th>)}</tr></thead>
        <tbody>
          {rows.map((r, i) => (
            <tr key={i} className="border-t border-line-soft" onClick={() => onPick?.(i)}>
              {cols.map((c) => <td key={c} className="p-1">{show(r[c])}</td>)}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

export function StrategyLab() {
  const [form, setForm] = useState({ qty: '0.01', fee_rate: '', entry_latency_ms: '100', exit_latency_ms: '100', horizons: '1,3,5,10', start: '', end: '' })
  const [chosen, setChosen] = useState<string[]>(Object.keys(RULES))
  const [runId, setRunId] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [sort, setSort] = useState('expectancy')
  const [split, setSplit] = useState('all')
  const [horizon, setHorizon] = useState(5)
  const [offset, setOffset] = useState(0)
  const [filter, setFilter] = useState('')
  const [detail, setDetail] = useState<Row[]>([])
  const [tuning, setTuning] = useState<Record<string, string>>({})

  const history = useAsync(() => call<{ run_id: string; created: number }[]>('/runs'), [runId])
  const cover = useAsync(() => call<Record<string, unknown>>('/coverage'), [])
  const catalog = useAsync(() => call<{ defaults: Record<string, unknown> & { events: Row } }>('/catalog'), [])
  const run = useAsync(async () => (runId ? call<Run>(`/runs/${runId}`) : null), [runId])
  const trades = useAsync(
    async () => (runId ? call<{ total: number; items: Trade[] }>(`/runs/${runId}/trades?limit=100&offset=${offset}${filter && `&strategy=${filter}`}`) : null),
    [runId, offset, filter],
  )

  async function start() {
    setBusy(true)
    setError('')
    const given = (events: boolean) => Object.fromEntries(Object.entries(tuning)
      .filter(([k, v]) => v !== '' && k.startsWith('events.') === events)
      .map(([k, v]) => [k.replace('events.', ''), Number(v)]))
    const ms = (v: string) => (v ? Date.parse(`${v}Z`) : null)
    try {
      const out = await call<{ run_id: string }>('/runs', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          qty: Number(form.qty), fee_rate: form.fee_rate === '' ? null : Number(form.fee_rate),
          entry_latency_ms: Number(form.entry_latency_ms), exit_latency_ms: Number(form.exit_latency_ms),
          horizons_s: form.horizons.split(',').map(Number), start_ms: ms(form.start), end_ms: ms(form.end),
          strategies: chosen, params: given(false), events: given(true),
        }),
      })
      setRunId(out.run_id)
      setOffset(0)
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setBusy(false)
    }
  }

  const data = run.data
  const rows = ((split === 'all' ? data?.summary : data?.splits[split]) ?? [])
    .filter((r) => chosen.includes(String(r.strategy)))
    .sort((a, b) => Number(b[sort] ?? -Infinity) - Number(a[sort] ?? -Infinity))
  const items = trades.data?.items ?? []
  const points = (key: 'entry' | 'exit', side?: number) =>
    items.filter((t) => side === undefined || t.side === side).map((t) => ({ t: t[`${key}_ns`] / 1e6, p: t[`${key}_price`] }))
  const from = items.length ? Math.min(...items.map((t) => t.entry_ns)) / 1e6 : 0
  const to = items.length ? Math.max(...items.map((t) => t.exit_ns)) / 1e6 : 0
  const prices = (data?.prices ?? []).map(([t, p]) => ({ t, p })).filter((x) => x.t >= from - 5000 && x.t <= to + 5000)

  return (
    <main className="flex flex-col gap-4 p-4 text-sm">
      <h1 className="text-lg">Strategy Lab</h1>
      <p className="text-faint">Hypothetical results from stored data. No orders are placed.</p>

      <section aria-label="Research configuration" className="flex flex-wrap gap-2">
        {Object.entries(form).map(([k, v]) => (
          <label key={k} className="flex flex-col">
            {k === 'start' || k === 'end' ? `${k} (UTC)` : k}
            <input className="border border-line-soft bg-transparent px-2 py-1" type={k === 'start' || k === 'end' ? 'datetime-local' : 'text'}
              value={v} onChange={(e) => setForm({ ...form, [k]: e.target.value })} />
          </label>
        ))}
        <button type="button" className="border border-line-soft px-3" disabled={busy || !chosen.length} onClick={() => void start()}>
          {busy ? 'Running…' : 'Run backtest'}
        </button>
        <label className="flex flex-col">
          History
          <select value={runId} onChange={(e) => { setRunId(e.target.value); setOffset(0) }}>
            <option value="">Select a run</option>
            {history.data?.map((h) => <option key={h.run_id} value={h.run_id}>{new Date(h.created * 1000).toLocaleString()}</option>)}
          </select>
        </label>
      </section>
      <details>
        <summary>Strategy parameters (blank = default)</summary>
        <div className="flex flex-wrap gap-2">
          {Object.entries({ ...catalog.data?.defaults, ...Object.fromEntries(Object.entries(catalog.data?.defaults.events ?? {}).map(([k, v]) => [`events.${k}`, v])) })
            .filter(([k]) => /threshold|_levels|_ms$|_bps$|min_|decay|fraction|wall_|refill|windows|match/.test(k) && !/latency|fill_wait|reset/.test(k))
            .map(([k, v]) => (
              <label key={k} className="flex flex-col text-xs">{k}
                <input className="border border-line-soft bg-transparent px-1" inputMode="decimal" placeholder={String(v)} value={tuning[k] ?? ''}
                  onChange={(e) => setTuning({ ...tuning, [k]: e.target.value })} />
              </label>
            ))}
        </div>
      </details>
      {error && <p role="alert" className="text-warn">{error}</p>}
      {(run.error ?? trades.error ?? history.error) && <p role="alert" className="text-warn">{(run.error ?? trades.error ?? history.error)?.message}</p>}
      {run.loading && runId && <p>Loading results…</p>}

      <fieldset className="flex flex-wrap gap-3">
        <legend>Strategies (checked ones run and show)</legend>
        {Object.keys(RULES).map((s, i) => (
          <label key={s} style={{ color: COLORS[i] }}>
            <input type="checkbox" checked={chosen.includes(s)} onChange={() => setChosen(chosen.includes(s) ? chosen.filter((x) => x !== s) : [...chosen, s])} /> {s}
          </label>
        ))}
      </fieldset>

      {!data ? <p className="text-faint">Run a backtest or pick one from history.</p> : (
        <>
          <section aria-label="Strategy comparison">
            <h2>Comparison</h2>
            <select aria-label="Data split" value={split} onChange={(e) => setSplit(e.target.value)}>
              {['all', 'development', 'validation', 'test'].map((s) => <option key={s}>{s}</option>)}
            </select>
            <Table cols={COLS} rows={rows} onSort={setSort} />
          </section>

          <section aria-label="Equity curves">
            <h2>Equity ({data.summary[0]?.basis}, quote currency)</h2>
            <select aria-label="Holding period" value={horizon} onChange={(e) => setHorizon(Number(e.target.value))}>
              {[...new Set(data.summary.map((r) => Number(r.horizon_s)))].map((h) => <option key={h} value={h}>{h}s</option>)}
            </select>
            <ResponsiveContainer width="100%" height={260}>
              <LineChart>
                <CartesianGrid strokeOpacity={0.15} />
                <XAxis dataKey="t" type="number" domain={['dataMin', 'dataMax']} tickFormatter={(t: number) => time(t * 1e6)} />
                <YAxis />
                <Tooltip />
                {Object.keys(RULES).map((s, i) => chosen.includes(s) && (
                  <Line key={s} name={s} dataKey="v" dot={false} stroke={COLORS[i]} isAnimationActive={false}
                    data={(data.equity[`${s}_${horizon}s`] ?? []).map(([ns, v]) => ({ t: ns / 1e6, v }))} />
                ))}
              </LineChart>
            </ResponsiveContainer>
          </section>

          <section aria-label="Trade explorer">
            <h2>Entries and trades</h2>
            <select aria-label="Trade strategy" value={filter} onChange={(e) => { setFilter(e.target.value); setOffset(0) }}>
              <option value="">All strategies</option>
              {Object.keys(RULES).map((s) => <option key={s}>{s}</option>)}
            </select>{' '}
            <button type="button" disabled={offset === 0} onClick={() => setOffset(offset - 100)}>Previous</button>{' '}
            <button type="button" disabled={offset + 100 >= (trades.data?.total ?? 0)} onClick={() => setOffset(offset + 100)}>Next</button>{' '}
            <span>{trades.data?.total ?? 0} trades</span>
            <p className="text-faint">Mid price (line), long entries (green), short entries (red), exits (grey).</p>
            <ResponsiveContainer width="100%" height={260}>
              <ScatterChart>
                <XAxis dataKey="t" type="number" domain={['dataMin', 'dataMax']} tickFormatter={(t: number) => time(t * 1e6)} />
                <YAxis dataKey="p" type="number" domain={['auto', 'auto']} />
                <Scatter data={prices} line={{ stroke: '#8d99ae' }} shape={() => <g />} isAnimationActive={false} />
                <Scatter data={points('entry', 1)} fill="#80ed99" isAnimationActive={false} />
                <Scatter data={points('entry', -1)} fill="#ef476f" isAnimationActive={false} />
                <Scatter data={points('exit')} fill="#8d99ae" isAnimationActive={false} />
              </ScatterChart>
            </ResponsiveContainer>
            <Table
              cols={['strategy', 'horizon_s', 'side', 'entry', 'entry_price', 'exit_price', 'slippage', 'fees', 'mae', 'mfe', 'net']}
              rows={items.map((t) => ({ ...t, side: t.side > 0 ? 'LONG' : 'SHORT', entry: time(t.entry_ns) }))}
              onPick={(i) => void call<object>(`/runs/${runId}/signals/${items[i]!.signal_id}`)
                .then((d) => setDetail(flatten((d as { signal: object }).signal)))
                .catch((e: Error) => setError(e.message))}
            />
            {detail.length > 0 && <section aria-label="Trade inspection"><h3>Conditions at entry signal</h3><Table cols={['field', 'value']} rows={detail} /></section>}
          </section>
        </>
      )}

      <details>
        <summary>Strategy details and default thresholds (untuned)</summary>
        <ul>{Object.entries(RULES).map(([k, v]) => <li key={k}><b>{k}</b> {v}</li>)}</ul>
        <pre className="text-xs">{JSON.stringify(catalog.data?.defaults, null, 2)}</pre>
      </details>
      <details>
        <summary>Data coverage</summary>
        {cover.loading && <p>Scanning stored data…</p>}
        {cover.error && <p role="alert">{cover.error.message}</p>}
        <pre className="max-h-80 overflow-auto text-xs">{JSON.stringify(cover.data, null, 2)}</pre>
      </details>
    </main>
  )
}
