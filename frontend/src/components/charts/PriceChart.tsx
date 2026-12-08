import {
  CandlestickSeries,
  ColorType,
  CrosshairMode,
  HistogramSeries,
  LineSeries,
  LineStyle,
  createChart,
  type IChartApi,
  type IPriceLine,
  type ISeriesApi,
  type UTCTimestamp,
} from 'lightweight-charts'
import { useEffect, useMemo, useRef, useState } from 'react'
import { Panel } from '@/components/common/Panel'
import { ErrorNotice } from '@/components/common/Notice'
import { useMarketStore } from '@/context/MarketContext'
import { useGate } from '@/hooks/useGate'
import { api } from '@/services/api'

type Style = 'candles' | 'line'
const INTERVALS = [
  { s: 5, label: '5s' },
  { s: 15, label: '15s' },
  { s: 60, label: '1m' },
] as const

const cssVar = (name: string): string => getComputedStyle(document.documentElement).getPropertyValue(name).trim() || '#888'
const T = (ms: number): UTCTimestamp => Math.floor(ms / 1000) as UTCTimestamp

export function PriceChart({ symbol }: { symbol: string }) {
  const store = useMarketStore()
  const gate = useGate()
  const host = useRef<HTMLDivElement>(null)
  const [style, setStyle] = useState<Style>('candles')
  const [intervalS, setIntervalS] = useState<number>(15)
  const [loadError, setLoadError] = useState<Error | null>(null)
  const [retry, setRetry] = useState(0)
  const styleRef = useRef(style)
  useEffect(() => {
    styleRef.current = style
  }, [style])

  const handles = useRef<{
    chart: IChartApi
    candles: ISeriesApi<'Candlestick'>
    mid: ISeriesApi<'Line'>
    delta: ISeriesApi<'Histogram'>
    pressure: ISeriesApi<'Line'>
    bidLine: IPriceLine
    askLine: IPriceLine
  } | null>(null)

  const key = useMemo(() => `${symbol}:${intervalS}:${retry}`, [symbol, intervalS, retry])

  useEffect(() => {
    const el = host.current
    if (!el) return
    const chart = createChart(el, {
      autoSize: true,
      layout: {
        background: { type: ColorType.Solid, color: 'transparent' },
        textColor: cssVar('--dim'),
        fontFamily: 'Instrument Sans Variable, system-ui, sans-serif',
        fontSize: 11,
        panes: { separatorColor: cssVar('--line'), separatorHoverColor: cssVar('--line') },
      },
      grid: { vertLines: { color: cssVar('--line-soft') }, horzLines: { color: cssVar('--line-soft') } },
      crosshair: { mode: CrosshairMode.Normal },
      rightPriceScale: { borderColor: cssVar('--line') },
      timeScale: { borderColor: cssVar('--line'), timeVisible: true, secondsVisible: intervalS < 60 },
    })
    const bid = cssVar('--bid')
    const ask = cssVar('--ask')
    const candles = chart.addSeries(CandlestickSeries, {
      upColor: bid, downColor: ask, borderUpColor: bid, borderDownColor: ask, wickUpColor: bid, wickDownColor: ask,
      priceLineVisible: false,
    })
    const mid = chart.addSeries(LineSeries, { color: cssVar('--text'), lineWidth: 2, visible: false, priceLineVisible: false })
    const bidLine = candles.createPriceLine({ price: 0, color: bid, lineWidth: 1, lineStyle: LineStyle.Dashed, axisLabelVisible: true, title: 'bid' })
    const askLine = candles.createPriceLine({ price: 0, color: ask, lineWidth: 1, lineStyle: LineStyle.Dashed, axisLabelVisible: true, title: 'ask' })
    const delta = chart.addSeries(HistogramSeries, { priceFormat: { type: 'volume' }, priceLineVisible: false, lastValueVisible: false }, 1)
    const pressure = chart.addSeries(LineSeries, { color: cssVar('--dim'), lineWidth: 2, priceLineVisible: false, lastValueVisible: true }, 2)
    pressure.createPriceLine({ price: 0, color: cssVar('--line'), lineWidth: 1, lineStyle: LineStyle.Solid, axisLabelVisible: false, title: '' })
    const panes = chart.panes()
    panes[1]?.setHeight(64)
    panes[2]?.setHeight(64)
    handles.current = { chart, candles, mid, delta, pressure, bidLine, askLine }
    candles.applyOptions({ visible: styleRef.current === 'candles' })
    mid.applyOptions({ visible: styleRef.current === 'line' })

    // ---- history
    const ctrl = new AbortController()
    const now = Date.now()
    const span = Math.min(5000 * intervalS * 1000, 2 * 3600_000)
    Promise.allSettled([
      api.candles(symbol, now - span, now + 60_000, intervalS, ctrl.signal),
      api.mid(symbol, now - span, now + 60_000, Math.max(intervalS, 5), ctrl.signal),
    ]).then(([c, m]) => {
      if (ctrl.signal.aborted) return
      if (c.status === 'fulfilled') {
        const data = c.value.data
        candles.setData(data.map((d) => ({ time: T(d.t), open: d.open, high: d.high, low: d.low, close: d.close })))
        delta.setData(
          data.map((d) => ({ time: T(d.t), value: d.buy_volume - d.sell_volume, color: d.buy_volume >= d.sell_volume ? bid : ask })),
        )
        lastBucket = data.length ? Math.floor(data[data.length - 1]!.t / 1000) : 0
        if (data.length) cur = { t: lastBucket, o: data.at(-1)!.open, h: data.at(-1)!.high, l: data.at(-1)!.low, c: data.at(-1)!.close, buy: data.at(-1)!.buy_volume, sell: data.at(-1)!.sell_volume }
      }
      if (m.status === 'fulfilled') {
        mid.setData(m.value.data.map((d) => ({ time: T(d.t), value: d.mid })))
        lastMidT = m.value.data.length ? Math.floor(m.value.data.at(-1)!.t / 1000) : 0
      }
      const failed = [c, m].find((r) => r.status === 'rejected')
      setLoadError(failed && failed.status === 'rejected' ? (failed.reason as Error) : null)
      chart.timeScale().fitContent()
    })

    // ---- live
    let lastBucket = 0
    let lastMidT = 0
    let cur: { t: number; o: number; h: number; l: number; c: number; buy: number; sell: number } | null = null
    const safe = (fn: () => void) => {
      try {
        fn()
      } catch {
        /* a point older than the series tail: ignore */
      }
    }
    const offTrade = store.on('trade', (tr) => {
      const t = Math.floor(tr.ts_ms / 1000 / intervalS) * intervalS
      if (t < lastBucket) return
      if (!cur || cur.t !== t) cur = { t, o: tr.price, h: tr.price, l: tr.price, c: tr.price, buy: 0, sell: 0 }
      cur.h = Math.max(cur.h, tr.price)
      cur.l = Math.min(cur.l, tr.price)
      cur.c = tr.price
      if (tr.side === 'buy') cur.buy += tr.qty
      else cur.sell += tr.qty
      lastBucket = t
      const c = cur
      safe(() => {
        candles.update({ time: t as UTCTimestamp, open: c.o, high: c.h, low: c.l, close: c.c })
        delta.update({ time: t as UTCTimestamp, value: c.buy - c.sell, color: c.buy >= c.sell ? bid : ask })
      })
    })
    const offMid = store.on('mid', (tick) => {
      const t = Math.floor(tick.t / 1000)
      if (t >= lastMidT) {
        lastMidT = t
        safe(() => mid.update({ time: t as UTCTimestamp, value: tick.mid }))
      }
      bidLine.applyOptions({ price: tick.bid })
      askLine.applyOptions({ price: tick.ask })
    })
    let lastPressureT = 0
    const offStore = store.subscribe(() => {
      const a = store.getState().analytics
      if (!a || a.pressure.direction === 'unavailable') return
      const t = Math.floor(a.ts_ms / 1000)
      if (t <= lastPressureT) return
      lastPressureT = t
      safe(() => pressure.update({ time: t as UTCTimestamp, value: a.pressure.score }))
    })
    const offInvalid = store.on('invalidate', () => {
      bidLine.applyOptions({ price: 0 }) // never leave stale bid/ask levels on the chart
      askLine.applyOptions({ price: 0 })
    })

    // ---- recolor when the colour scheme changes
    const mo = new MutationObserver(() => {
      const b = cssVar('--bid')
      const a = cssVar('--ask')
      candles.applyOptions({ upColor: b, downColor: a, borderUpColor: b, borderDownColor: a, wickUpColor: b, wickDownColor: a })
      bidLine.applyOptions({ color: b })
      askLine.applyOptions({ color: a })
    })
    mo.observe(document.documentElement, { attributes: true, attributeFilter: ['data-scheme'] })

    return () => {
      ctrl.abort()
      mo.disconnect()
      offTrade()
      offMid()
      offStore()
      offInvalid()
      handles.current = null
      chart.remove()
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, store])

  useEffect(() => {
    handles.current?.candles.applyOptions({ visible: style === 'candles' })
    handles.current?.mid.applyOptions({ visible: style === 'line' })
  }, [style])

  return (
    <Panel
      title="Price"
      className="min-h-[360px]"
      actions={
        <>
          {!gate.ok && <span className="text-xs text-warn" role="status">Live updates paused</span>}
          <div className="seg" role="group" aria-label="Chart style">
            <button type="button" aria-pressed={style === 'candles'} onClick={() => setStyle('candles')}>Candles</button>
            <button type="button" aria-pressed={style === 'line'} onClick={() => setStyle('line')}>Mid line</button>
          </div>
          <div className="seg" role="group" aria-label="Candle interval">
            {INTERVALS.map((i) => (
              <button key={i.s} type="button" aria-pressed={intervalS === i.s} onClick={() => setIntervalS(i.s)}>{i.label}</button>
            ))}
          </div>
        </>
      }
    >
      <div className="flex min-h-0 flex-1 flex-col">
        {loadError && <ErrorNotice title="History could not be loaded" message={`${loadError.message}. The chart continues with live data.`} onRetry={() => setRetry((r) => r + 1)} />}
        <div ref={host} className="min-h-[330px] flex-1" role="img" aria-label="Price chart with candles, bid and ask reference lines, trade delta and pressure score" />
        <p className="px-3 pb-1.5 text-xs text-faint">Lower panes: trade delta per candle (aggressive buys minus sells) and the pressure score. Dashed lines mark the best bid and ask.</p>
      </div>
    </Panel>
  )
}
