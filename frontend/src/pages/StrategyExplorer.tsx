import { useEffect, useState } from 'react'
import { useAsync } from '@/hooks/useAsync'

const API = `${(import.meta.env.VITE_API_BASE as string | undefined) ?? ''}/api/v1/strategy-lab`
const IDS = ['E001', 'E002', 'E003', 'E004', 'E005', 'E006', 'E007', 'E008', 'E009']

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(API + path, init)
  const body = (await res.json()) as unknown
  if (!res.ok) throw new Error(JSON.stringify((body as { detail?: unknown }).detail ?? res.status))
  return body as T
}

type Price = [number, number, number, Record<string, number>?]
interface Condition { name: string; actual: number; operator: string; required: number; passed: boolean }
interface Signal { conditions: Condition[]; id: number; strategy: string; side: number; time_ns: number; price: number; value: number; threshold: number; features: object }
interface Feed { status?: string; prices: Price[]; signals: Signal[] }
const stamp = (ms: number) => new Date(ms).toISOString().replace('T', ' ').slice(0, 19) + ' UTC'

function Chart({ prices, signals, selected, onPick }: { prices: Price[]; signals: Signal[]; selected?: number; onPick: (s: Signal) => void }) {
  const first = prices[0]
  const last = prices[prices.length - 1]
  if (!first || !last) return <p className="text-faint">No price points to show.</p>
  const lo = Math.min(...prices.map((p) => p[1]))
  const hi = Math.max(...prices.map((p) => p[1]))
  const x = (ms: number) => ((ms - first[0]) / (last[0] - first[0] || 1)) * 980 + 10
  const y = (v: number) => 270 - ((v - lo) / (hi - lo || 1)) * 240
  // lift the pen across segment changes and time gaps
  const d = prices.map((p, i) => {
    const q = prices[i - 1]
    return `${!q || q[2] !== p[2] || p[0] - q[0] > 5000 ? 'M' : 'L'}${x(p[0])} ${y(p[1])}`
  }).join(' ')
  return (
    <svg viewBox="0 0 1000 300" role="img" aria-label="Mid price with strategy signals" className="w-full">
      <path d={d} fill="none" stroke="#8d99ae" />
      {signals.filter((s) => s.time_ns / 1e6 >= first[0]).map((s) => (
        <text key={s.id} x={x(s.time_ns / 1e6)} y={y(s.price) + (s.side > 0 ? 16 : -6)} textAnchor="middle" cursor="pointer"
          fontSize={s.id === selected ? 24 : 13} fill={s.side > 0 ? '#80ed99' : '#ef476f'} onClick={() => onPick(s)}>
          {s.side > 0 ? '▲' : '▼'}
          <title>{`${s.strategy} ${s.side > 0 ? 'UP' : 'DOWN'} ${stamp(s.time_ns / 1e6)}`}</title>
        </text>
      ))}
      <text x="10" y="14" fontSize="12" fill="#8d99ae">{`${stamp(first[0])} → ${stamp(last[0])}  |  ${lo} – ${hi}`}</text>
    </svg>
  )
}

const THRESHOLDS: Record<string, string> = { E001: 'obi_threshold', E002: 'ofi_threshold', E003: 'mlofi_threshold', E004: 'micro_threshold_bps', E005: 'delta_threshold' }

function Indicator({ prices, id, threshold }: { prices: Price[]; id: string; threshold: number }) {
  const first = prices[0]
  const last = prices[prices.length - 1]
  const seen = prices.filter((p) => p[3]?.[id] !== undefined)
  if (!first || !last || !seen.length) return <p className="text-faint">{id}: no indicator values here.</p>
  const max = Math.max(threshold, ...seen.map((p) => Math.abs(p[3]?.[id] ?? 0))) || 1
  const x = (ms: number) => ((ms - first[0]) / (last[0] - first[0] || 1)) * 980 + 10
  const y = (v: number) => 50 - (v / max) * 45
  return (
    <svg viewBox="0 0 1000 100" role="img" aria-label={`${id} indicator`} className="w-full">
      {[threshold, 0, -threshold].map((t) => <line key={t} x1="10" x2="990" y1={y(t)} y2={y(t)} stroke="#8d99ae" strokeDasharray={t ? '4' : undefined} opacity="0.5" />)}
      {seen.map((p) => <circle key={p[0]} cx={x(p[0])} cy={y(p[3]?.[id] ?? 0)} r="1.5" fill="#4cc9f0" />)}
      <text x="10" y="12" fontSize="11" fill="#8d99ae">{`${id} (dashed: ±${threshold})`}</text>
    </svg>
  )
}

export function StrategyExplorer() {
  const [mode, setMode] = useState<'historical' | 'live'>('historical')
  const [chosen, setChosen] = useState(['E001'])
  const [range, setRange] = useState({ start: '', end: '' })
  const [data, setData] = useState<Feed | null>(null)
  const [cursor, setCursor] = useState(0)
  const [playing, setPlaying] = useState(false)
  const [speed, setSpeed] = useState(1)
  const [frozen, setFrozen] = useState(false)
  const [picked, setPicked] = useState<Signal | null>(null)
  const [message, setMessage] = useState('')
  const [stacked, setStacked] = useState(false)
  const [zoom, setZoom] = useState(0)
  const [check, setCheck] = useState<string[]>([])
  const catalog = useAsync(() => call<{ defaults: Record<string, unknown> }>('/catalog'), [])
  const blocks = useAsync(() => call<{ start_ms: number; end_ms: number }[]>('/blocks'), [])
  const fail = (e: Error) => setMessage(e.message)
  const total = data?.prices.length ?? 0

  useEffect(() => {
    if (!playing) return
    const id = window.setInterval(() => setCursor((c) => Math.min(c + 1, total - 1)), 1000 / speed)
    return () => window.clearInterval(id)
  }, [playing, speed, total])

  useEffect(() => {
    if (mode !== 'live' || frozen) return
    const id = window.setInterval(() => {
      call<Feed>('/live').then((d) => { setData(d); setCursor(Math.max(d.prices.length - 1, 0)) }).catch(fail)
    }, 1000)
    return () => window.clearInterval(id)
  }, [mode, frozen])

  async function load() {
    setMessage('Loading…')
    setPlaying(false)
    try {
      const pre = await call<{ depth_coverage: number; trades: number; warnings: string[] }>(`/preflight?start_ms=${Date.parse(`${range.start}Z`)}&end_ms=${Date.parse(`${range.end}Z`)}`)
      setCheck([`Depth coverage ${Math.round(pre.depth_coverage * 100)}%, ${pre.trades} trades`, ...pre.warnings])
      const run = await call<{ run_id: string }>('/runs', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ strategies: chosen, horizons_s: [1], start_ms: Date.parse(`${range.start}Z`) || null, end_ms: Date.parse(`${range.end}Z`) || null }),
      })
      const [detail, signals] = await Promise.all([call<{ prices: Price[] }>(`/runs/${run.run_id}`), call<Signal[]>(`/runs/${run.run_id}/signals`)])
      setData({ prices: detail.prices, signals })
      setCursor(0)
      setPicked(null)
      setMessage(detail.prices.length ? '' : 'No replayable data in this range.')
    } catch (e) {
      fail(e as Error)
    }
  }

  const now = data?.prices[cursor]?.[0] ?? 0
  const signals = (data?.signals ?? []).filter((s) => chosen.includes(s.strategy) && s.time_ns / 1e6 < now + 1000)
  const jump = (dir: 1 | -1) => {
    const times = (data?.signals ?? []).filter((s) => chosen.includes(s.strategy)).map((s) => s.time_ns / 1e6)
    const t = dir > 0 ? times.find((v) => v >= now + 1000) : [...times].reverse().find((v) => v < now)
    const i = t === undefined ? -1 : (data?.prices.findIndex((p) => p[0] + 1000 > t) ?? -1)
    if (i >= 0) setCursor(i)
  }
  const button = 'border border-line-soft px-2'
  const upTo = data?.prices.slice(0, cursor + 1) ?? []
  const view = zoom ? upTo.filter((p) => p[0] > now - zoom * 1000) : upTo
  const pick = (s: Signal) => { setPicked(s); setPlaying(false); if (mode === 'live') setFrozen(true) }

  return (
    <main className="flex flex-col gap-3 p-4 text-sm">
      <h1 className="text-lg">Strategy Explorer</h1>
      <div className="flex gap-3">
        {(['historical', 'live'] as const).map((m) => (
          <label key={m}><input type="radio" checked={mode === m} onChange={() => { setMode(m); setData(null); setPicked(null); setPlaying(false); setMessage('') }} /> {m === 'live' ? 'Real-time market data' : 'Historical recorded data'}</label>
        ))}
      </div>
      <div className="flex flex-wrap gap-3">
        {IDS.map((id) => (
          <label key={id}><input type="checkbox" checked={chosen.includes(id)} onChange={() => setChosen(chosen.includes(id) ? chosen.filter((x) => x !== id) : [...chosen, id])} /> {id}</label>
        ))}
      </div>

      {mode === 'historical' ? (
        <div className="flex flex-wrap gap-2">
          <select aria-label="Collection block" onChange={(e) => {
            const b = blocks.data?.[Number(e.target.value)]
            if (b) setRange({ start: new Date(b.start_ms).toISOString().slice(0, 19), end: new Date(b.end_ms + 1000).toISOString().slice(0, 19) })
          }}>
            <option value="">{blocks.loading ? 'Scanning…' : 'Recorded blocks (unvalidated)'}</option>
            {blocks.data?.map((b, i) => <option key={b.start_ms} value={i}>{`${stamp(b.start_ms)} → ${stamp(b.end_ms)} (${Math.round((b.end_ms - b.start_ms) / 60000)} min)`}</option>)}
          </select>
          {(['start', 'end'] as const).map((k) => (
            <label key={k}>{k} (UTC) <input type="datetime-local" step="1" value={range[k]} onChange={(e) => setRange({ ...range, [k]: e.target.value })} /></label>
          ))}
          <button type="button" className={button} disabled={!range.start || !chosen.length} onClick={() => void load()}>Load and replay</button>
          {blocks.error && <p role="alert">{blocks.error.message}</p>}
        </div>
      ) : (
        <div className="flex gap-2">
          <button type="button" className={button} disabled={!chosen.length} onClick={() => void call<Feed>(`/live?strategies=${chosen.join(',')}`, { method: 'POST' }).then(() => setMessage('')).catch(fail)}>Start live analysis</button>
          <button type="button" className={button} onClick={() => void call('/live/stop', { method: 'POST' }).catch(fail)}>Stop</button>
          <button type="button" className={button} onClick={() => setFrozen(!frozen)}>{frozen ? 'Resume display' : 'Pause display'}</button>
          <span role="status">{data?.status ?? 'stopped'}{frozen ? ' (display paused; analysis continues)' : ''}</span>
        </div>
      )}
      {message && <p role="alert">{message}</p>}

      {mode === 'historical' && check.length > 0 && <ul>{check.map((w) => <li key={w}>{w}</li>)}</ul>}
      <div className="flex gap-3">
        <label><input type="checkbox" checked={stacked} onChange={() => setStacked(!stacked)} /> Stacked comparison</label>
        <label>Window <select value={zoom} onChange={(e) => setZoom(Number(e.target.value))}>
          {[[0, 'All'], [30, '30 s'], [60, '1 min'], [300, '5 min'], [900, '15 min']].map(([v, l]) => <option key={v} value={v}>{l}</option>)}
        </select></label>
      </div>
      {stacked ? chosen.map((id) => (
        <section key={id} aria-label={`${id} chart`}>
          <h2>{id}: {signals.filter((s) => s.strategy === id && s.side > 0).length} up, {signals.filter((s) => s.strategy === id && s.side < 0).length} down</h2>
          <Chart prices={view} signals={signals.filter((s) => s.strategy === id)} selected={picked?.id} onPick={pick} />
        </section>
      )) : <Chart prices={view} signals={signals} selected={picked?.id} onPick={pick} />}
      {chosen.filter((id) => THRESHOLDS[id]).map((id) => <Indicator key={id} prices={view} id={id} threshold={Number(catalog.data?.defaults[THRESHOLDS[id]!] ?? 0)} />)}

      {mode === 'historical' && total > 0 && (
        <div className="flex flex-wrap gap-2">
          <button type="button" className={button} onClick={() => setPlaying(!playing)}>{playing ? 'Pause' : 'Play'}</button>
          <button type="button" className={button} onClick={() => setCursor(0)}>Restart</button>
          <button type="button" className={button} onClick={() => setCursor(Math.max(cursor - 1, 0))}>Step back</button>
          <button type="button" className={button} onClick={() => setCursor(Math.min(cursor + 1, total - 1))}>Step</button>
          <button type="button" className={button} onClick={() => jump(-1)}>Previous signal</button>
          <button type="button" className={button} onClick={() => jump(1)}>Next signal</button>
          <button type="button" className={button} onClick={() => setCursor(total - 1)}>Show all</button>
          <select aria-label="Replay speed" value={speed} onChange={(e) => setSpeed(Number(e.target.value))}>
            {[0.25, 0.5, 1, 2, 5, 10, 25, 50].map((v) => <option key={v} value={v}>{v}x</option>)}
          </select>
          <input aria-label="Replay position" type="range" className="grow" max={total - 1} value={cursor} onChange={(e) => setCursor(Number(e.target.value))} />
        </div>
      )}

      {picked && (
        <section aria-label="Signal inspector">
          <h2>{picked.strategy} {picked.side > 0 ? 'UP' : 'DOWN'} at {stamp(picked.time_ns / 1e6)}</h2>
          <p>Mid {picked.price} · value {picked.value} · threshold {picked.threshold}</p>
          <ul>{picked.conditions.map((c) => <li key={c.name}>{c.passed ? '✓' : '✗'} {c.name}: {c.actual} {c.operator} {c.required}</li>)}</ul>
          <pre className="text-xs">{JSON.stringify(picked.features, null, 2)}</pre>
        </section>
      )}
    </main>
  )
}
