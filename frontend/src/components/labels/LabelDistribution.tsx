import { GLYPH, secs } from '@/components/labels/labelModel'
import type { LabelSet } from '@/types/labels'

const CLASSES = [['DOWN', 'down'], ['NEUTRAL', 'neutral'], ['UP', 'up']] as const

export function LabelDistribution({ set, horizon, onHorizon }: { set: LabelSet; horizon: number; onHorizon: (h: number) => void }) {
  return (
    <div className="lbl-pad">
      {set.config.horizons_ms.map((h) => {
        const c = set.per_horizon_ms[String(h)]
        if (!c) return null
        const labelled = c.DOWN + c.NEUTRAL + c.UP
        const pct = (v: number) => (labelled ? (100 * v) / labelled : 0)
        return (
          <button key={h} type="button" className="lbl-dist" aria-pressed={h === horizon} onClick={() => onHorizon(h)}>
            <span className="lbl-dist-name">{secs(h)}{h === set.config.primary_horizon_ms ? ' (primary)' : ''}</span>
            <span className="lbl-bar" aria-hidden>
              {CLASSES.map(([k, cls]) => <span key={k} className={`lbl-bg ${cls}`} style={{ flexGrow: c[k] }} title={`${k}: ${c[k]}`} />)}
            </span>
            <span className="lbl-dist-values">
              {CLASSES.map(([k]) => <span key={k}>{GLYPH[k]} {k} {c[k].toLocaleString('en-US')} ({pct(c[k]).toFixed(1)}%)</span>)}
              <span className="muted">not labelled: {c.incomplete_future_horizon} cut short, {c.insufficient_volatility_history} too little history, {c.ambiguous} ambiguous</span>
            </span>
          </button>
        )
      })}
      <p className="lbl-note">Neighbouring decisions are 100 ms apart and share almost the same future, so these counts are not independent examples.</p>
    </div>
  )
}
