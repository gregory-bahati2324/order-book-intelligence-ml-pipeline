import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from 'react'

export type PanelId = 'heatmap' | 'price' | 'ladder' | 'tape' | 'pressure' | 'flow' | 'liquidity' | 'prediction'
export type ColorScheme = 'sonar' | 'classic'
export type Preset = 'overview' | 'flow' | 'heatmap'

export interface Settings {
  panels: Record<PanelId, boolean>
  colorScheme: ColorScheme
  depth: number
  preset: Preset | 'custom'
}

export const ALL_PANELS: { id: PanelId; label: string }[] = [
  { id: 'heatmap', label: 'Liquidity heatmap' },
  { id: 'price', label: 'Price chart' },
  { id: 'ladder', label: 'Order book' },
  { id: 'tape', label: 'Trades' },
  { id: 'pressure', label: 'Market pressure' },
  { id: 'flow', label: 'Imbalance and flow' },
  { id: 'liquidity', label: 'Liquidity events' },
  { id: 'prediction', label: 'Predictions' },
]

const on = (ids: PanelId[]): Record<PanelId, boolean> =>
  Object.fromEntries(ALL_PANELS.map((p) => [p.id, ids.includes(p.id)])) as Record<PanelId, boolean>

export const PRESETS: Record<Preset, { label: string; panels: Record<PanelId, boolean> }> = {
  overview: { label: 'Overview', panels: on(['heatmap', 'price', 'ladder', 'tape', 'pressure', 'flow', 'liquidity', 'prediction']) },
  flow: { label: 'Order flow', panels: on(['price', 'ladder', 'tape', 'pressure', 'flow', 'liquidity']) },
  heatmap: { label: 'Heatmap focus', panels: on(['heatmap', 'ladder', 'pressure']) },
}

export const DEFAULT_SETTINGS: Settings = { panels: PRESETS.overview.panels, colorScheme: 'sonar', depth: 14, preset: 'overview' }
const KEY = 'obis.settings.v1'

function load(): Settings {
  try {
    const raw = localStorage.getItem(KEY)
    if (!raw) return DEFAULT_SETTINGS
    const p = JSON.parse(raw) as Partial<Settings>
    return {
      ...DEFAULT_SETTINGS,
      ...p,
      panels: { ...DEFAULT_SETTINGS.panels, ...(p.panels ?? {}) },
    }
  } catch {
    return DEFAULT_SETTINGS
  }
}

interface Ctx {
  settings: Settings
  togglePanel: (id: PanelId) => void
  applyPreset: (p: Preset) => void
  setColorScheme: (c: ColorScheme) => void
  setDepth: (n: number) => void
}

const SettingsCtx = createContext<Ctx | null>(null)

export function SettingsProvider({ children }: { children: ReactNode }) {
  const [settings, setSettings] = useState<Settings>(load)

  useEffect(() => {
    try {
      localStorage.setItem(KEY, JSON.stringify(settings))
    } catch {
      /* storage unavailable: settings simply don't persist */
    }
    document.documentElement.dataset.scheme = settings.colorScheme
  }, [settings])

  const togglePanel = useCallback((id: PanelId) => {
    setSettings((s) => ({ ...s, preset: 'custom', panels: { ...s.panels, [id]: !s.panels[id] } }))
  }, [])
  const applyPreset = useCallback((p: Preset) => setSettings((s) => ({ ...s, preset: p, panels: PRESETS[p].panels })), [])
  const setColorScheme = useCallback((colorScheme: ColorScheme) => setSettings((s) => ({ ...s, colorScheme })), [])
  const setDepth = useCallback((depth: number) => setSettings((s) => ({ ...s, depth })), [])

  const value = useMemo(
    () => ({ settings, togglePanel, applyPreset, setColorScheme, setDepth }),
    [settings, togglePanel, applyPreset, setColorScheme, setDepth],
  )
  return <SettingsCtx.Provider value={value}>{children}</SettingsCtx.Provider>
}

export function useSettings(): Ctx {
  const c = useContext(SettingsCtx)
  if (!c) throw new Error('useSettings must be used inside SettingsProvider')
  return c
}
