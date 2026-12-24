import { useEffect, useState } from 'react'
import { ErrorNotice, Skeleton } from '@/components/common/Notice'
import { MarketProvider } from '@/context/MarketContext'
import { SettingsProvider, useSettings } from '@/context/SettingsContext'
import { useAsync } from '@/hooks/useAsync'
import { Header } from '@/layouts/Header'
import { Dashboard } from '@/pages/Dashboard'
import { LabelExplorer } from '@/pages/LabelExplorer'
import { StrategyExplorer } from '@/pages/StrategyExplorer'
import { StrategyLab } from '@/pages/StrategyLab'
import { api } from '@/services/api'

const SYMBOL_KEY = 'obis.symbol'

function Shell() {
  const { settings } = useSettings()
  const symbols = useAsync((s) => api.symbols(s), [])
  const models = useAsync((s) => api.models(s), [])
  const [requested, setSymbol] = useState<string>(() => localStorage.getItem(SYMBOL_KEY) ?? 'BTCUSDT')
  // fall back to a tracked symbol if the remembered one is not served (derived, no effect)
  const served = symbols.data?.symbols
  const symbol = served && served.length > 0 && !served.some((s) => s.symbol === requested) ? served[0]!.symbol : requested
  useEffect(() => {
    localStorage.setItem(SYMBOL_KEY, symbol)
  }, [symbol])

  const simulated = symbols.data?.data_source === 'simulated'

  return (
    <div className="flex flex-1 flex-col">
      {simulated && (
        <div role="alert" className="border-b border-warn bg-water-2 px-4 py-1.5 text-center text-sm text-warn">
          Simulated feed. Everything shown is synthetic development data, not market data.
        </div>
      )}
      <MarketProvider symbol={symbol} depth={settings.depth}>
        <Header symbols={symbols.data} symbol={symbol} onSymbol={setSymbol} />
        {symbols.error && !symbols.data ? (
          <ErrorNotice
            title="Cannot reach the market data service"
            message={`${symbols.error.message}. Check that the backend is running; this page will not show data it cannot verify.`}
            onRetry={symbols.reload}
          />
        ) : symbols.loading && !symbols.data ? (
          <Skeleton lines={4} label="Connecting to the service" />
        ) : (
          <Dashboard symbol={symbol} models={models} />
        )}
      </MarketProvider>
      <footer className="border-t border-line-soft px-4 py-2 text-xs text-faint">
        Experimental research tool. Analytics and predictions are not investment advice and do not place orders.
      </footer>
    </div>
  )
}

type View = 'market' | 'labels' | 'lab' | 'explorer'

function Views() {
  const [view, setView] = useState<View>(() => (window.location.hash === '#labels' ? 'labels' : window.location.hash === '#lab' ? 'lab' : window.location.hash === '#explorer' ? 'explorer' : 'market'))
  const show = (v: View) => {
    window.history.replaceState(null, '', v === 'market' ? window.location.pathname : `#${v}`)
    setView(v)
  }
  return (
    <div className="flex min-h-full flex-col">
      <nav className="flex items-center gap-2 border-b border-line-soft px-4 py-1.5" aria-label="View">
        <div className="seg">
          <button type="button" aria-pressed={view === 'market'} onClick={() => show('market')}>Live market</button>
          <button type="button" aria-pressed={view === 'labels'} onClick={() => show('labels')}>Labels</button>
          <button type="button" aria-pressed={view === 'lab'} onClick={() => show('lab')}>Strategy lab</button>
          <button type="button" aria-pressed={view === 'explorer'} onClick={() => show('explorer')}>Strategy explorer</button>
        </div>
      </nav>
      {/* the label explorer reads stored research data and opens no market stream */}
      {view === 'explorer' ? <StrategyExplorer /> : view === 'lab' ? <StrategyLab /> : view === 'labels' ? <LabelExplorer /> : <Shell />}
    </div>
  )
}

export default function App() {
  return (
    <SettingsProvider>
      <Views />
    </SettingsProvider>
  )
}
