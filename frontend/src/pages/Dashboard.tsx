import { PressurePanel } from '@/components/analytics/PressurePanel'
import { FlowPanel } from '@/components/analytics/FlowPanel'
import { LiquidityPanel } from '@/components/analytics/LiquidityPanel'
import { PriceChart } from '@/components/charts/PriceChart'
import { LiquidityHeatmap } from '@/components/heatmap/LiquidityHeatmap'
import { OrderBookLadder } from '@/components/orderbook/OrderBookLadder'
import { TradeTape } from '@/components/orderbook/TradeTape'
import { PredictionPanel } from '@/components/predictions/PredictionPanel'
import { useSettings } from '@/context/SettingsContext'
import type { AsyncState } from '@/hooks/useAsync'
import { StatStrip } from '@/layouts/StatStrip'
import type { ModelsResponse } from '@/types/market'

/** Wide screens: charts on the left, book and tape on the right, analytics underneath. */
export function Dashboard({ symbol, models }: { symbol: string; models: AsyncState<ModelsResponse> }) {
  const { settings } = useSettings()
  const p = settings.panels
  const hasCharts = p.heatmap || p.price
  const hasBook = p.ladder || p.tape
  const analytics = [p.pressure, p.flow, p.liquidity, p.prediction].filter(Boolean).length

  return (
    <>
      <StatStrip models={models.data} />
      <main className="grid flex-1 grid-cols-1 content-start gap-3 p-3 lg:grid-cols-[minmax(0,1fr)_340px]">
        {hasCharts && (
          <div className="grid min-w-0 content-start gap-3">
            {p.heatmap && <LiquidityHeatmap symbol={symbol} />}
            {p.price && <PriceChart symbol={symbol} />}
          </div>
        )}
        {hasBook && (
          <div className={`grid min-w-0 content-start gap-3 ${hasCharts ? '' : 'lg:col-span-2 lg:grid-cols-2'}`}>
            {p.ladder && <OrderBookLadder />}
            {p.tape && <TradeTape />}
          </div>
        )}
        {analytics > 0 && (
          <div className={`grid gap-3 lg:col-span-2 ${analytics >= 4 ? 'md:grid-cols-2 xl:grid-cols-4' : analytics === 3 ? 'md:grid-cols-3' : analytics === 2 ? 'md:grid-cols-2' : ''}`}>
            {p.pressure && <PressurePanel />}
            {p.flow && <FlowPanel />}
            {p.liquidity && <LiquidityPanel />}
            {p.prediction && <PredictionPanel models={models} />}
          </div>
        )}
        {!hasCharts && !hasBook && analytics === 0 && (
          <p className="p-6 text-dim lg:col-span-2">All panels are hidden. Use Layout to show some.</p>
        )}
      </main>
    </>
  )
}
