import { useState } from 'react'
import { ErrorNotice, Skeleton } from '@/components/common/Notice'
import { Panel } from '@/components/common/Panel'
import { ImpulseEventChart } from '@/components/labels/ImpulseEventChart'
import { changed, classShares, compareRows, describeEvent, INPUT_NAMES, preset, validate } from '@/components/labels/impulseModel'
import { ImpulseParams } from '@/components/labels/ImpulseParams'
import { ImpulseTimeline } from '@/components/labels/ImpulseTimeline'
import { secs } from '@/components/labels/labelModel'
import { useAsync } from '@/hooks/useAsync'
import { labelsApi } from '@/services/labelsApi'
import type { ImpulseConfig, ImpulseFindKind, ImpulsePreview, ImpulseSet } from '@/types/labels'
import { fmtTime } from '@/utils/format'

const WINDOWS = [60_000, 120_000, 300_000, 900_000]
const KINDS: ImpulseFindKind[] = ['UP', 'DOWN', 'STRONG', 'SMALL', 'FALSE_BREAKOUT', 'OVERLAP', 'NEUTRAL']
const KIND_TEXT: Record<ImpulseFindKind, string> = {
  UP: 'UP training direction', DOWN: 'DOWN training direction', STRONG: 'strong movement', SMALL: 'small movement',
  FALSE_BREAKOUT: 'false breakout', OVERLAP: 'suppressed overlap', NEUTRAL: 'NEUTRAL decision',
}
const pct = (v: number) => `${Math.round(v * 100)}%`

function Seg({ label, options, value, text, onChange }: { label: string; options: number[]; value: number; text: (v: number) => string; onChange: (v: number) => void }) {
  return (
    <div className="seg" role="group" aria-label={label}>
      {options.map((o) => <button key={o} type="button" aria-pressed={o === value} onClick={() => onChange(o)}>{text(o)}</button>)}
    </div>
  )
}

interface Compared { a: ImpulsePreview; b: ImpulsePreview }

function Compare({ set, start, windowMs, onCompare }: { set: ImpulseSet; start: number; windowMs: number; onCompare: (events: ImpulsePreview['events'] | null) => void }) {
  const [edit, setEdit] = useState<ImpulseConfig>(set.config)
  const [result, setResult] = useState<Compared | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const problem = validate(edit)
  const diff = changed(set.config, edit)
  const args = Object.entries(diff).map(([k, v]) => `--set ${k}=${String(v)}`).join(' ')

  const run = async () => {
    setBusy(true)
    setError('')
    try {
      const [a, b] = await Promise.all([
        labelsApi.impulsePreview(set, start, windowMs, set.config),
        labelsApi.impulsePreview(set, start, windowMs, edit),
      ])
      setResult({ a, b })
      onCompare(b.events)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Comparison failed')
    } finally {
      setBusy(false)
    }
  }
  const apply = (next: ImpulseConfig) => { setEdit(next); setResult(null); onCompare(null) }
  const rows = result ? compareRows(result.a.summary, result.b.summary) : []
  const sa = result ? classShares(result.a.summary) : null
  const sb = result ? classShares(result.b.summary) : null

  return (
    <>
      <div className="lbl-pad lbl-controls">
        <button type="button" className="ctl" onClick={() => apply(set.config)}>Reset to stored (A)</button>
        <button type="button" className="ctl" onClick={() => apply(preset(set.config, 'stricter'))}>Stricter</button>
        <button type="button" className="ctl" onClick={() => apply(preset(set.config, 'looser'))}>Looser</button>
        <span className="lbl-gap" />
        <button type="button" className="ctl" disabled={busy || problem !== null} onClick={() => void run()}>
          {busy ? 'Comparing…' : `Compare on the ${secs(windowMs)} shown`}
        </button>
      </div>
      <p className="lbl-note">A is this label set as stored; B is your edit. Both are detected live on the stored price path of the window above; nothing is saved and no label changes.</p>
      <ImpulseParams base={set.config} value={edit} onChange={(next) => { setEdit(next); setResult(null); onCompare(null) }} />
      {error && <ErrorNotice title="Comparison failed" message={error} />}
      {result && (
        <div className="lbl-pad">
          <div className="lbl-scroll">
            <table className="lbl-table">
              <thead><tr><th>In this window</th><th>A (stored)</th><th>B (edited)</th><th>B − A</th></tr></thead>
              <tbody>
                {rows.map((r) => (
                  <tr key={r.label}><td>{r.label}</td><td>{r.a ?? '—'}</td><td>{r.b ?? '—'}</td><td>{r.delta == null ? '—' : `${r.delta > 0 ? '+' : ''}${r.delta}`}</td></tr>
                ))}
                {sa && sb && (
                  <tr><td>Share UP / DOWN / NEUTRAL</td>
                    <td>{pct(sa.UP)} / {pct(sa.DOWN)} / {pct(sa.NEUTRAL)}</td><td>{pct(sb.UP)} / {pct(sb.DOWN)} / {pct(sb.NEUTRAL)}</td><td /></tr>
                )}
              </tbody>
            </table>
          </div>
          <p className="lbl-note">B’s movements are drawn in lane B of the timeline above.</p>
        </div>
      )}
      {args && !problem && (
        <div className="lbl-pad">
          <h4>To store B for training</h4>
          <code className="imp-cmd">python -m app.ml labels --runs {set.run_id} --method impulse_onset {args}</code>
        </div>
      )}
    </>
  )
}

export function ImpulseExplorer({ set }: { set: ImpulseSet }) {
  const cfg = set.config
  const [windowMs, setWindow] = useState(120_000)
  const [ts, setTs] = useState(set.first_ts_ms)
  const [start, setStart] = useState(set.first_ts_ms)
  const [context, setContext] = useState(20_000)
  const [kind, setKind] = useState<ImpulseFindKind>('UP')
  const [message, setMessage] = useState('')
  const [showRejected, setShowRejected] = useState(true)
  const [compare, setCompare] = useState<ImpulsePreview['events'] | null>(null)

  const timeline = useAsync((s) => labelsApi.impulseTimeline(set, start, windowMs, s), [start, windowMs])
  const detail = useAsync((s) => labelsApi.impulseEvent(set, ts, context, s), [ts, context])

  const lastStart = Math.max(set.first_ts_ms, set.last_ts_ms - windowMs + set.cadence_ms)
  const open = (t: number) => {
    const clamped = Math.min(set.last_ts_ms, Math.max(set.first_ts_ms, t))
    setTs(clamped)
    setMessage('')
    if (clamped < start || clamped >= start + windowMs) setStart(Math.min(lastStart, Math.max(set.first_ts_ms, clamped - windowMs / 4)))
  }
  const here = detail.data?.event.movement_start_ts ?? ts
  const jump = async (direction: 'next' | 'prev') => {
    try {
      const hit = await labelsApi.impulseFind(set, kind, here, direction)
      if (hit.ts_ms == null) setMessage(`No ${direction === 'next' ? 'later' : 'earlier'} ${KIND_TEXT[kind]}.`)
      else {
        open(hit.ts_ms)
        setMessage(`${KIND_TEXT[kind]} ${hit.position} of ${hit.episodes}`)
      }
    } catch (e) {
      setMessage(e instanceof Error ? e.message : 'Search failed')
    }
  }
  const data = detail.data
  const why = data ? describeEvent(data.event) : null
  const o = set.outcomes
  const st = set.movements_by_strength
  const ref = cfg.start_reference === 'onset' ? 'the first departure beyond the onset threshold' : 'the rolling local low/high used as the measuring reference'

  return (
    <>
      <Panel title="How candidates receive training labels">
        <div className="lbl-pad">
          <ol className="lbl-rules">
            <li>A point is labelled by what the price does right after it, found on the price path rather than decided for every {set.cadence_ms} ms timestamp. Distances are {cfg.vol_method === 'atr' ? 'average-true-range' : 'realized'} volatility over the previous {secs(cfg.vol_lookback_ms)}, never below a floor in bps.</li>
            <li><b>Step 1, sharp impulse:</b> within {secs(cfg.sharp_window_ms)} the price moves {cfg.sharp_multiplier}× volatility (at least {cfg.sharp_min_bps} bps) away from a recent local reference, up or down. No market-wide reversal is required. During this phase, maximum pullback is {Math.round(cfg.impulse_pullback_fraction * 100)}% of the sharp distance.</li>
            <li><b>Step 2, continuation:</b> only after the sharp impulse, price must extend by another {cfg.significant_multiplier}× volatility (at least {cfg.significant_min_bps} bps) in the same direction within {secs(cfg.continuation_window_ms)}, giving back at most {Math.round(cfg.pullback_fraction * 100)}% of the sharp distance. If it stalls or pulls back more, it is a false breakout.</li>
            <li><b>▲ UP / ▼ DOWN</b> are directional training classes. Confirmed movements qualify after both steps; completed <b>false-breakout candidates</b> also contribute UP/DOWN training decisions based on their sharp-impulse direction. A false breakout is not a confirmed movement and is never NEUTRAL. <b>Small</b> and <b>strong</b> describe confirmed-movement strength only. Training decisions end at least {cfg.onset_lead_ms} ms before the candidate start, so the model never sees the future move.</li>
            <li><b>● NEUTRAL</b> decisions come only from quiet periods: no movement starts within {secs(cfg.neutral_horizon_ms)} after them, none ended within {secs(cfg.neutral_cooldown_ms)} before, and at least {secs(cfg.neutral_spacing_ms)} apart.</li>
          </ol>
        </div>
      </Panel>

      <Panel title="What was found">
        <div className="lbl-pad lbl-scroll">
          <table className="lbl-table">
            <thead><tr><th /><th>Small</th><th>Strong</th><th>Decisions for training</th></tr></thead>
            <tbody>
              <tr><td>▲ UP</td><td>{st.UP.small}</td><td>{st.UP.strong}</td><td>{set.samples.UP}</td></tr>
              <tr><td>▼ DOWN</td><td>{st.DOWN.small}</td><td>{st.DOWN.strong}</td><td>{set.samples.DOWN}</td></tr>
              <tr><td>● NEUTRAL</td><td colSpan={2}>quiet periods only</td><td>{set.samples.NEUTRAL}</td></tr>
            </tbody>
          </table>
          <div className="imp-outcomes">
            <h4>Candidate outcomes (not movement counts)</h4>
            <ul className="imp-outcome-list">
              <li><b>{o.false_breakout.toLocaleString('en-US')}</b> false breakouts: completed sharp impulses that failed continuation; their selected pre-event decisions are included in the UP/DOWN training counts above.</li>
              <li><b>{o.overlap_suppressed.toLocaleString('en-US')}</b> overlap-suppressed candidates: excluded from directional training.</li>
              <li><b>{o.incomplete.toLocaleString('en-US')}</b> incomplete candidates: not judged because the available data ended too early; excluded from directional training.</li>
            </ul>
          </div>
          <p className="lbl-note">The movement columns count confirmed events only. The training-decision columns include eligible decisions before confirmed movements and completed false breakouts.</p>
        </div>
      </Panel>

      <Panel title="Candidates over time" actions={<Seg label="Time window" options={WINDOWS} value={windowMs} text={(w) => `${w / 60_000} min`} onChange={(w) => { setWindow(w); setCompare(null); setStart(Math.min(Math.max(set.first_ts_ms, ts - w / 4), Math.max(set.first_ts_ms, set.last_ts_ms - w))) }} />}>
        {timeline.error ? <ErrorNotice title="Timeline could not be loaded" message={timeline.error.message} onRetry={timeline.reload} />
          : !timeline.data ? <Skeleton label="Loading timeline" />
          : <ImpulseTimeline data={timeline.data} compare={compare} selected={data?.event.movement_start_ts ?? ts} showRejected={showRejected} onPick={open} />}
        <div className="lbl-pad">
          <input className="lbl-range" type="range" aria-label="Move through the data" min={set.first_ts_ms} max={lastStart} step={1000} value={Math.min(start, lastStart)} onChange={(e) => { setStart(Number(e.target.value)); setCompare(null) }} />
          <ul className="lbl-legend">
            <li><i className="sw fill-up" />▲ UP</li><li><i className="sw fill-down" />▼ DOWN</li>
            <li><svg width="12" height="12" aria-hidden><circle cx="6" cy="6" r="4" className="lbl-impulse up" /></svg>movement start</li>
            <li><svg width="12" height="12" aria-hidden><circle cx="6" cy="6" r="3.5" className="imp-sharp up" /></svg>end of the sharp move</li>
            <li><svg width="12" height="12" aria-hidden><path d="M6,1l5,5l-5,5l-5,-5z" className="imp-confirm up" /></svg>continued to the significant distance</li>
            <li><svg width="12" height="12" aria-hidden><rect x="3" y="3" width="6" height="6" className="imp-peak" /></svg>peak</li>
            <li>thick line: the movement (thicker = strong)</li>
            <li><svg width="12" height="12" aria-hidden><circle cx="6" cy="6" r="4.5" className="imp-rej false-breakout up" /></svg>false breakout: direction retained for UP/DOWN training</li>
            <li><svg width="12" height="12" aria-hidden><circle cx="6" cy="6" r="4.5" className="imp-rej" /></svg>overlap-suppressed candidate: excluded</li>
          </ul>
          <label className="imp-check"><input type="checkbox" checked={showRejected} onChange={(e) => setShowRejected(e.target.checked)} /> Show rejected candidates (false breakouts, suppressed overlaps)</label>
        </div>
      </Panel>

      <Panel title="One candidate / movement">
        <div className="lbl-pad lbl-controls">
          <label>Find <select className="ctl" value={kind} onChange={(e) => { setKind(e.target.value as ImpulseFindKind); setMessage('') }}>{KINDS.map((k) => <option key={k} value={k}>{KIND_TEXT[k]}</option>)}</select></label>
          <button type="button" className="ctl" onClick={() => void jump('prev')}>← Previous</button>
          <button type="button" className="ctl" onClick={() => void jump('next')}>Next →</button>
          <span className="lbl-gap" />
          <Seg label="History shown" options={[20_000, cfg.vol_lookback_ms]} value={context} text={(v) => `${secs(v)} history`} onChange={setContext} />
          {message && <span role="status" className="muted">{message}</span>}
        </div>
        {detail.error ? <ErrorNotice title="Movement could not be loaded" message={detail.error.message} onRetry={detail.reload} />
          : !data || !why ? <Skeleton lines={6} label="Loading movement" />
          : (
            <>
              <div className="lbl-pad">
                <p className="muted">Start at {fmtTime(data.event.movement_start_ts)}.{String(data.event.movement_start_ts % 1000).padStart(3, '0')} local time · {data.event.outcome === 'movement' ? 'confirmed' : data.event.outcome === 'false_breakout' ? 'continuation failed' : data.event.outcome.replaceAll('_', ' ')} at {fmtTime(data.event.outcome === 'movement' ? data.event.confirmation_ts : data.event.end_ts)}.{String((data.event.outcome === 'movement' ? data.event.confirmation_ts : data.event.end_ts) % 1000).padStart(3, '0')}</p>
                <h3 className="lbl-headline">{(data.event.outcome === 'movement' || data.event.outcome === 'false_breakout') && <span className={`lbl-chip ${data.event.label_name.toLowerCase()}`} aria-hidden>{data.event.direction > 0 ? '▲' : '▼'}</span>}{why.headline}</h3>
              </div>
              <ImpulseEventChart detail={data} />
              <ul className="lbl-legend">
                <li><i className="sw zone-input" />what the model could see (up to the last input T)</li>
                <li><i className="sw zone-future" />after T: used only to decide the label</li>
              </ul>
              <div className="lbl-pad lbl-columns">
                <div>
                  <h4>What happened, in order</h4>
                  <ol className="lbl-rules">{why.steps.map((s) => <li key={s}>{s}</li>)}</ol>
                </div>
                <div>
                  <h4>Decisions taken before it</h4>
                  {data.decisions.length === 0 ? <p className="muted">No training decisions were selected for this candidate in this label set. The event outcome remains visible separately from sample eligibility.</p> : (
                    <table className="lbl-table">
                      <thead><tr><th>Time</th><th>Label</th><th>Before the start</th></tr></thead>
                      <tbody>{data.decisions.map((r) => <tr key={r.ts_ms}><td>{fmtTime(r.ts_ms)}.{String(r.ts_ms % 1000).padStart(3, '0')}</td><td>{r.label_name}</td><td>{r.lead_ms} ms</td></tr>)}</tbody>
                    </table>
                  )}
                  {data.inputs && (
                    <>
                      <h4>Some inputs known at the last decision</h4>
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

      <Panel title="Compare parameter sets">
        <Compare key={set.label_id} set={set} start={start} windowMs={windowMs} onCompare={setCompare} />
      </Panel>
    </>
  )
}

