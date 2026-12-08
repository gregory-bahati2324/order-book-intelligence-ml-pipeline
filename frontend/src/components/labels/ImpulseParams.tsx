import { GROUPS, PARAMS, validate } from '@/components/labels/impulseModel'
import type { ImpulseConfig } from '@/types/labels'

/** Every impulse-onset parameter with what it does. Edits are local: nothing is stored until
 *  the same values are given to `python -m app.ml labels --method impulse_onset`. */
export function ImpulseParams({ base, value, onChange }: {
  /** The stored label set's parameters; changed ones are marked. */
  base: ImpulseConfig
  value: ImpulseConfig
  onChange: (next: ImpulseConfig) => void
}) {
  const problem = validate(value)
  const set = (key: keyof ImpulseConfig, raw: string) => {
    const meta = PARAMS.find((p) => p.key === key)!
    const next = meta.step === undefined ? raw : Number(raw)
    if (typeof next === 'number' && Number.isNaN(next)) return
    onChange({ ...value, [key]: next } as ImpulseConfig)
  }
  return (
    <div className="imp-params">
      {GROUPS.map((g) => (
        <fieldset key={g} className="imp-group">
          <legend>{g}</legend>
          {PARAMS.filter((p) => p.group === g).map((p) => {
            const id = `imp-${p.key}`
            const edited = value[p.key] !== base[p.key]
            return (
              <div key={p.key} className={`imp-param${edited ? ' edited' : ''}`}>
                <label htmlFor={id}>{p.label}{p.unit ? <span className="muted"> ({p.unit})</span> : null}{edited && <b aria-label="changed from the stored value"> ●</b>}</label>
                {p.key === 'vol_method' ? (
                  <select id={id} className="ctl" value={value.vol_method} onChange={(e) => set(p.key, e.target.value)}>
                    <option value="realized">realized</option><option value="atr">atr</option>
                  </select>
                ) : p.key === 'start_reference' ? (
                  <select id={id} className="ctl" value={value.start_reference} onChange={(e) => set(p.key, e.target.value)}>
                    <option value="origin">origin</option><option value="onset">onset</option>
                  </select>
                ) : (
                  <input id={id} className="ctl" type="number" step={p.step} min={p.min} value={value[p.key] as number} onChange={(e) => set(p.key, e.target.value)} />
                )}
                <small className="muted">{p.help}</small>
              </div>
            )
          })}
        </fieldset>
      ))}
      {problem && <p role="alert" className="imp-problem">{problem}</p>}
    </div>
  )
}
