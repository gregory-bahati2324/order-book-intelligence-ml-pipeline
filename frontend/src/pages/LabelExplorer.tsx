import { useState } from 'react'
import { Empty, ErrorNotice, Skeleton } from '@/components/common/Notice'
import { Panel } from '@/components/common/Panel'
import { DecisionChart } from '@/components/labels/DecisionChart'
import { ImpulseExplorer } from '@/components/labels/ImpulseExplorer'
import { LabelDistribution } from '@/components/labels/LabelDistribution'
import { explain, GLYPH, secs, verdict } from '@/components/labels/labelModel'
import { LabelTimeline } from '@/components/labels/LabelTimeline'
import '@/components/labels/labels.css'
import { useAsync } from '@/hooks/useAsync'
import { labelsApi } from '@/services/labelsApi'
import type { FindKind, ImpulseSet, LabelSet } from '@/types/labels'
import { fmtTime } from '@/utils/format'

const WINDOWS = [60_000, 120_000, 300_000, 900_000]
const KINDS: FindKind[] = ['UP', 'DOWN', 'NEUTRAL', 'AMBIGUOUS', 'UNLABELLED']
const INPUT_NAMES: Record<string, string> = {
  spread_bps: 'Spread (bps)', obi_1: 'Imbalance, best level', obi_5: 'Imbalance, 5 levels',
  ofi_scaled_5000: 'Order-flow imbalance, 5 s (scaled)', delta_ratio_5000: 'Aggressive buy/sell balance, 5 s',
  momentum_bps: 'Momentum (bps)', rvol_bps_5000: 'Realized volatility, 5 s (bps)',
}

function Seg<T extends number>({ label, options, value, text, onChange }: { label: string; options: T[]; value: number; text: (v: T) => string; onChange: (v: T) => void }) {
  return (
    <div className="seg" role="group" aria-label={label}>
      {options.map((o) => <button key={o} type="button" aria-pressed={o === value} onClick={() => onChange(o)}>{text(o)}</button>)}
    </div>
  )
}

function Explorer({ set }: { set: LabelSet }) {
  const cfg = set.config
  const [horizon, setHorizon] = useState(cfg.primary_horizon_ms)
  const [windowMs, setWindow] = useState(120_000)
  const [ts, setTs] = useState(set.first_ts_ms)
  const [start, setStart] = useState(set.first_ts_ms)
  const [context, setContext] = useState(20_000)
  const [kind, setKind] = useState<FindKind>('UP')
  const [message, setMessage] = useState('')

  const timeline = useAsync((s) => labelsApi.timeline(set, horizon, start, windowMs, s), [horizon, start, windowMs])
  const detail = useAsync((s) => labelsApi.detail(set, horizon, ts, context, s), [horizon, ts, context])

  const lastStart = Math.max(set.first_ts_ms, set.last_ts_ms - windowMs + set.cadence_ms)
  const open = (t: number) => {
    const clamped = Math.min(set.last_ts_ms, Math.max(set.first_ts_ms, t))
    setTs(clamped)
    setMessage('')
    if (clamped < start || clamped >= start + windowMs) setStart(Math.min(lastStart, Math.max(set.first_ts_ms, clamped - windowMs / 4)))
  }
  const jump = async (direction: 'next' | 'prev') => {
    try {
      const hit = await labelsApi.find(set, horizon, kind, detail.data?.ts_ms ?? ts, direction)
      if (hit.ts_ms == null) setMessage(`No ${direction === 'next' ? 'later' : 'earlier'} ${kind} episode.`)
      else {
        open(hit.ts_ms)
        setMessage(`${kind} episode ${hit.position} of ${hit.episodes}`)
      }
    } catch (e) {
      setMessage(e instanceof Error ? e.message : 'Search failed')
    }
  }

  const data = detail.data && detail.data.horizon_ms === horizon ? detail.data : null
  const row = data?.horizons.find((r) => r.horizon_ms === horizon)
  const spread = data?.inputs?.values.spread_bps ?? null
  const why = row ? explain(row, cfg, spread) : null

  return (
    <>
      <Panel title="How a decision gets its label">
        <div className="lbl-pad">
          <ol className="lbl-rules">
            <li>Every {set.cadence_ms} ms is one decision at time T, starting from the mid price.</li>
            <li>Two barriers are placed around it: {cfg.up_multiplier}× (up) and {cfg.down_multiplier}× (down) the expected movement over the horizon, measured from the previous {secs(cfg.vol_lookback_ms)} ({cfg.vol_method === 'atr' ? 'average true range' : 'realized volatility'}). Neither is ever closer than {cfg.min_move_bps} bps{cfg.cost_multiple > 0 ? `, or ${cfg.cost_multiple}× (fee ${cfg.round_trip_fee_bps} bps + spread)` : '. The trading-cost floor is off'}.</li>
            <li><b>▲ UP</b> if the upper barrier is touched first within the horizon, <b>▼ DOWN</b> if the lower one is, <b>● NEUTRAL</b> if neither is.</li>
            <li><b>✕ No label</b> if the horizon is cut off by a gap or the end of data, history is too short, or both barriers are touched within {cfg.ambiguity_interval_ms} ms{cfg.ambiguity_policy === 'neutral' ? ' (this set calls that last case NEUTRAL)' : ''}.</li>
          </ol>
        </div>
      </Panel>

      <Panel title="Label counts by horizon">
        <LabelDistribution set={set} horizon={horizon} onHorizon={setHorizon} />
      </Panel>

      <Panel title="Labels over time" actions={<Seg label="Time window" options={WINDOWS} value={windowMs} text={(w) => `${w / 60_000} min`} onChange={(w) => { setWindow(w); setStart(Math.min(Math.max(set.first_ts_ms, ts - w / 4), Math.max(set.first_ts_ms, set.last_ts_ms - w))) }} />}>
        {timeline.error ? <ErrorNotice title="Timeline could not be loaded" message={timeline.error.message} onRetry={timeline.reload} />
          : !timeline.data ? <Skeleton label="Loading timeline" />
          : <LabelTimeline data={timeline.data} selected={data?.ts_ms ?? ts} onPick={open} />}
        <div className="lbl-pad">
          <input className="lbl-range" type="range" aria-label="Move through the data" min={set.first_ts_ms} max={lastStart} step={1000} value={Math.min(start, lastStart)} onChange={(e) => setStart(Number(e.target.value))} />
          <ul className="lbl-legend">
            <li><i className="sw fill-up" />▲ UP</li><li><i className="sw fill-neutral" />● NEUTRAL</li>
            <li><i className="sw fill-down" />▼ DOWN</li><li><i className="sw fill-none" />✕ no label</li>
          </ul>
        </div>
      </Panel>

      <Panel title="One decision" actions={<Seg label="Horizon" options={cfg.horizons_ms} value={horizon} text={secs} onChange={setHorizon} />}>
        <div className="lbl-pad lbl-controls">
          <label>Find <select className="ctl" value={kind} onChange={(e) => { setKind(e.target.value as FindKind); setMessage('') }}>{KINDS.map((k) => <option key={k}>{k}</option>)}</select></label>
          <button type="button" className="ctl" onClick={() => void jump('prev')}>← Previous</button>
          <button type="button" className="ctl" onClick={() => void jump('next')}>Next →</button>
          <span className="lbl-gap" />
          <button type="button" className="ctl" onClick={() => open((data?.ts_ms ?? ts) - set.cadence_ms)}>−{set.cadence_ms} ms</button>
          <button type="button" className="ctl" onClick={() => open((data?.ts_ms ?? ts) + set.cadence_ms)}>+{set.cadence_ms} ms</button>
          <Seg label="History shown" options={[20_000, cfg.vol_lookback_ms]} value={context} text={(v) => `${secs(v)} history`} onChange={setContext} />
          {message && <span role="status" className="muted">{message}</span>}
        </div>
        {detail.error ? <ErrorNotice title="Decision could not be loaded" message={detail.error.message} onRetry={detail.reload} />
          : !data || !row || !why ? <Skeleton lines={6} label="Loading decision" />
          : (
            <>
              <div className="lbl-pad">
                <p className="muted">Decision at {fmtTime(data.ts_ms)}.{String(data.ts_ms % 1000).padStart(3, '0')} local time ({new Date(data.ts_ms).toISOString().replace('T', ' ').replace('Z', ' UTC')})</p>
                <h3 className="lbl-headline"><span className={`lbl-chip ${verdict(row).toLowerCase()}`} aria-hidden>{GLYPH[verdict(row)]}</span>{why.headline}</h3>
              </div>
              <DecisionChart detail={data} row={row} cfg={cfg} />
              <div className="lbl-pad lbl-columns">
                <div>
                  <h4>Why, step by step</h4>
                  <ol className="lbl-rules">{why.steps.map((s) => <li key={s}>{s}</li>)}</ol>
                  {why.costNote && <p className="lbl-cost">{why.costNote}</p>}
                </div>
                <div>
                  <h4>Same moment, every horizon</h4>
                  <div className="lbl-scroll">
                    <table className="lbl-table">
                      <thead><tr><th>Horizon</th><th>Label</th><th>Barrier ▲ / ▼ bps</th><th>Max ▲ / ▼ bps</th></tr></thead>
                      <tbody>
                        {data.horizons.map((r) => (
                          <tr key={r.horizon_ms} aria-current={r.horizon_ms === horizon || undefined}>
                            <td><button type="button" className="lbl-link" onClick={() => setHorizon(r.horizon_ms)}>{secs(r.horizon_ms)}</button></td>
                            <td>{GLYPH[verdict(r)]} {verdict(r) === 'NONE' ? r.status_name.replaceAll('_', ' ') : verdict(r)}</td>
                            <td>{r.up_barrier_bps?.toFixed(2) ?? '—'} / {r.down_barrier_bps?.toFixed(2) ?? '—'}</td>
                            <td>{r.max_up_bps?.toFixed(2) ?? '—'} / {r.max_down_bps?.toFixed(2) ?? '—'}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                  {data.inputs && (
                    <>
                      <h4>Some inputs known at T</h4>
                      <table className="lbl-table">
                        <tbody>{Object.entries(INPUT_NAMES).filter(([k]) => k in data.inputs!.values).map(([k, name]) => <tr key={k}><td>{name}</td><td>{data.inputs!.values[k]?.toFixed(3) ?? 'missing'}</td></tr>)}</tbody>
                      </table>
                    </>
                  )}
                </div>
              </div>
            </>
          )}
      </Panel>
    </>
  )
}

type Method = 'impulse_onset' | 'first_passage'

export function LabelExplorer() {
  const sets = useAsync((s) => labelsApi.sets(s), [])
  const [chosen, setChosen] = useState(0)
  const [picked, setPicked] = useState<Method | null>(null)
  if (sets.error && !sets.data) return <ErrorNotice title="Cannot load labels" message={`${sets.error.message}. Start the viewer server: python -m app.ml serve --data-dir <folder>`} onRetry={sets.reload} />
  if (!sets.data) return <Skeleton lines={4} label="Loading labelled runs" />
  const legacy = sets.data.sets
  const impulse = sets.data.impulse_sets ?? []
  const method: Method = picked ?? (impulse.length ? 'impulse_onset' : 'first_passage')
  const list: (LabelSet | ImpulseSet)[] = method === 'impulse_onset' ? impulse : legacy
  const set = list[chosen] ?? list[0]
  const empty = 'No labels found in this data folder yet. Run “python -m app.ml replay” and then “python -m app.ml labels” (add “--method impulse_onset” for movement-onset labels), or make demo data with “python -m app.ml demo-data”.'
  if (!legacy.length && !impulse.length) return <Empty>{empty}</Empty>
  return (
    <main className="lbl-page">
      {sets.data.simulated && <div role="alert" className="lbl-banner">Synthetic demo data. It shows how labelling works and says nothing about any real market.</div>}
      <div className="lbl-controls">
        <div className="seg" role="group" aria-label="Labelling method">
          <button type="button" aria-pressed={method === 'impulse_onset'} onClick={() => { setPicked('impulse_onset'); setChosen(0) }}>Impulse onset (v2)</button>
          <button type="button" aria-pressed={method === 'first_passage'} onClick={() => { setPicked('first_passage'); setChosen(0) }}>First-passage (legacy)</button>
        </div>
        {set && (
          <label>Labelled run <select className="ctl" value={chosen} onChange={(e) => setChosen(Number(e.target.value))}>
            {list.map((s, i) => <option key={s.run_id + s.label_id} value={i}>{s.symbol} · run {s.run_id.slice(0, 6)} · labels {s.label_id.slice(0, 6)}</option>)}
          </select></label>
        )}
        {set && <span className="muted">{fmtTime(set.first_ts_ms)} to {fmtTime(set.last_ts_ms)} (local time)</span>}
      </div>
      {!set ? <Empty>{method === 'impulse_onset' ? 'No impulse onset labels for this data yet. Run “python -m app.ml labels --runs <run> --method impulse_onset”.' : empty}</Empty>
        : method === 'impulse_onset' ? <ImpulseExplorer key={set.run_id + set.label_id} set={impulse[chosen] ?? impulse[0]!} />
        : <Explorer key={set.run_id + set.label_id} set={legacy[chosen] ?? legacy[0]!} />}
    </main>
  )
}
