import { Settings2 } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { StatusPill } from '@/components/common/StatusPill'
import { ALL_PANELS, PRESETS, useSettings, type Preset } from '@/context/SettingsContext'
import type { SymbolsResponse } from '@/types/market'

function PanelMenu() {
  const { settings, togglePanel, applyPreset, setColorScheme } = useSettings()
  const [open, setOpen] = useState(false)
  const ref = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (!open) return
    const onDoc = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false)
    }
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && setOpen(false)
    document.addEventListener('mousedown', onDoc)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('mousedown', onDoc)
      document.removeEventListener('keydown', onKey)
    }
  }, [open])
  return (
    <div className="relative" ref={ref}>
      <button type="button" className="ctl inline-flex items-center gap-1.5" aria-haspopup="true" aria-expanded={open} onClick={() => setOpen((o) => !o)}>
        <Settings2 size={14} aria-hidden /> Layout
      </button>
      {open && (
        <div role="group" aria-label="Layout settings" className="absolute right-0 z-30 mt-1.5 w-64 rounded-md border border-line bg-water-1 p-3 shadow-none">
          <p className="mb-1.5 text-xs text-dim">Preset</p>
          <div className="seg mb-3 w-full">
            {(Object.keys(PRESETS) as Preset[]).map((p) => (
              <button key={p} type="button" className="flex-1" aria-pressed={settings.preset === p} onClick={() => applyPreset(p)}>
                {PRESETS[p].label}
              </button>
            ))}
          </div>
          <p className="mb-1 text-xs text-dim">Panels</p>
          <ul className="m-0 mb-3 list-none space-y-1 p-0">
            {ALL_PANELS.map((p) => (
              <li key={p.id}>
                <label className="flex cursor-pointer items-center gap-2">
                  <input type="checkbox" checked={settings.panels[p.id]} onChange={() => togglePanel(p.id)} />
                  {p.label}
                </label>
              </li>
            ))}
          </ul>
          <p className="mb-1.5 text-xs text-dim">Colors</p>
          <div className="seg w-full">
            <button type="button" className="flex-1" aria-pressed={settings.colorScheme === 'sonar'} onClick={() => setColorScheme('sonar')}>Blue and amber</button>
            <button type="button" className="flex-1" aria-pressed={settings.colorScheme === 'classic'} onClick={() => setColorScheme('classic')}>Green and red</button>
          </div>
        </div>
      )}
    </div>
  )
}

export function Header({
  symbols,
  symbol,
  onSymbol,
}: {
  symbols: SymbolsResponse | null
  symbol: string
  onSymbol: (s: string) => void
}) {
  const list = symbols?.symbols ?? []
  return (
    <header className="flex flex-wrap items-center gap-x-4 gap-y-2 border-b border-line-soft px-4 py-2.5">
      <h1 className="flex items-center gap-2 text-[15px] font-semibold">
        <svg width="20" height="20" viewBox="0 0 32 32" aria-hidden>
          <g strokeLinecap="round" strokeWidth="2.6" fill="none">
            <path d="M5 10h13" stroke="var(--ask)" />
            <path d="M5 15.5h18" stroke="var(--ask)" opacity=".55" />
            <path d="M12 21h15" stroke="var(--bid)" />
            <path d="M8 26.5h19" stroke="var(--bid)" opacity=".55" />
          </g>
        </svg>
        Order book intelligence
      </h1>
      <label className="flex items-center gap-1.5 text-dim">
        <span>Symbol</span>
        <select className="ctl" value={symbol} onChange={(e) => onSymbol(e.target.value)} aria-label="Symbol">
          {list.length === 0 && <option value={symbol}>{symbol}</option>}
          {list.map((s) => (
            <option key={s.symbol} value={s.symbol}>{s.symbol}</option>
          ))}
        </select>
      </label>
      <label className="flex items-center gap-1.5 text-dim">
        <span>Exchange</span>
        <select className="ctl" aria-label="Exchange" value="binance_usdm" disabled={true} title="Only Binance USD-M Futures is connected">
          <option value="binance_usdm">Binance USD-M Futures</option>
        </select>
      </label>
      <div className="ml-auto flex items-center gap-3">
        <StatusPill />
        <PanelMenu />
      </div>
    </header>
  )
}
