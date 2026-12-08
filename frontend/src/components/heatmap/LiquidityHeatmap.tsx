import { useCallback, useEffect, useRef, useState } from 'react'
import { ErrorNotice } from '@/components/common/Notice'
import { Panel } from '@/components/common/Panel'
import {
  HeatStore,
  PALETTES,
  buildHeatImage,
  cellAt,
  clampPan,
  historyPlan,
  priceIndex,
  visibleColumns,
  visiblePriceRows,
  zoomSpan,
  type CellHit,
  type HeatImage,
  type HeatMode,
  type HeatView,
} from '@/components/heatmap/heatmapModel'
import { useSettings } from '@/context/SettingsContext'
import { useMarketStore } from '@/context/MarketContext'
import { useGate } from '@/hooks/useGate'
import { ApiError, api } from '@/services/api'
import type { HeatmapFrame } from '@/types/market'
import { fmtPrice, fmtQty, fmtTime } from '@/utils/format'

const RANGES = [
  { sec: 300, label: '5 min' },
  { sec: 900, label: '15 min' },
  { sec: 1800, label: '30 min' },
  { sec: 3600, label: '1 hour' },
] as const
const HALF_RANGE_BPS = [2, 4, 8, 15, 25] as const
const MODES: { id: HeatMode; label: string; hint: string }[] = [
  { id: 'both', label: 'Both', hint: 'Bid and ask displayed size' },
  { id: 'bid', label: 'Bids', hint: 'Bid displayed size only' },
  { id: 'ask', label: 'Asks', hint: 'Ask displayed size only' },
  { id: 'delta', label: 'Changes', hint: 'Additions (bright) and withdrawals (violet) between columns' },
]
interface DataState {
  key: string
  info: { columns: number; bucket: number; mid: number } | null
  loading: boolean
  error: Error | null
}

const AXIS_W = 62
const PROFILE_W = 56
const TIME_H = 22
const cssVar = (n: string): string => getComputedStyle(document.documentElement).getPropertyValue(n).trim() || '#888'

function niceStep(range: number, target: number): number {
  const raw = range / target
  const mag = 10 ** Math.floor(Math.log10(raw))
  const f = raw / mag
  return (f < 1.5 ? 1 : f < 3.5 ? 2 : f < 7.5 ? 5 : 10) * mag
}

export function LiquidityHeatmap({ symbol }: { symbol: string }) {
  const store = useMarketStore()
  const gate = useGate()
  const { settings } = useSettings()
  const palette = PALETTES[settings.colorScheme]

  const [mode, setMode] = useState<HeatMode>('both')
  const [rangeSec, setRangeSec] = useState<number>(300)
  const [halfBps, setHalfBps] = useState<number>(8)
  const [gain, setGain] = useState(1)
  const [view, setView] = useState<HeatView>({ span: 300, pan: 0, halfRows: 30, shift: 0 })
  // until the user zooms/pans, the time span follows how much data we have (state, not a ref)
  const [autoFit, setAutoFit] = useState(true)
  const [halfOverride, setHalfOverride] = useState<number | null>(null)
  const [reloadKey, setReloadKey] = useState(0)
  const [data, setData] = useState<DataState>({ key: '', info: null, loading: true, error: null })
  const [hover, setHover] = useState<{ x: number; y: number; hit: CellHit; plotW: number } | null>(null)

  const wrap = useRef<HTMLDivElement>(null)
  const canvas = useRef<HTMLCanvasElement>(null)
  const heat = useRef<HeatStore | null>(null)
  const imgCache = useRef<{ key: string; img: HeatImage } | null>(null)
  const off = useRef<HTMLCanvasElement | null>(null)
  const raf = useRef(0)
  const drag = useRef<{ x: number; y: number; view: HeatView } | null>(null)
  const geom = useRef({ w: 0, h: 0, plotW: 0, plotH: 0, x0: 0, cols: [0, 0] as [number, number], rows: [0, 0] as [number, number] })
  const live = useRef<{ view: HeatView; mode: HeatMode; gain: number; palette: typeof palette; feedOk: boolean }>({
    view, mode, gain, palette, feedOk: gate.ok,
  })

  const colMs = historyPlan(rangeSec).intervalS * 1000

  // ---- derived view (computed during render; nothing here needs an effect)
  const requestKey = `${symbol}|${rangeSec}|${reloadKey}`
  const d: DataState = data.key === requestKey ? data : { key: requestKey, info: null, loading: true, error: null }
  const columns = d.info?.columns ?? 0
  const maxSpan = historyPlan(rangeSec).columns
  const autoSpan = Math.min(maxSpan, Math.max(60, Math.round(columns * 1.15)))
  const derivedHalf = d.info ? Math.max(4, Math.round(((halfBps / 1e4) * d.info.mid) / d.info.bucket)) : 30
  const eff: HeatView = { span: autoFit ? autoSpan : view.span, pan: view.pan, halfRows: halfOverride ?? derivedHalf, shift: view.shift }
  const patchData = useCallback((key: string, patch: Partial<DataState>) => {
    setData((prev) => ({ ...(prev.key === key ? prev : { key, info: null, loading: true, error: null }), ...patch }))
  }, [])

  // ------------------------------------------------------------------ drawing
  const draw = useCallback(() => {
    raf.current = 0
    const cv = canvas.current
    const box = wrap.current
    if (!cv || !box) return
    const dpr = window.devicePixelRatio || 1
    const w = Math.max(10, box.clientWidth)
    const h = Math.max(10, box.clientHeight)
    if (cv.width !== Math.round(w * dpr) || cv.height !== Math.round(h * dpr)) {
      cv.width = Math.round(w * dpr)
      cv.height = Math.round(h * dpr)
      cv.style.width = `${w}px`
      cv.style.height = `${h}px`
    }
    const ctx = cv.getContext('2d')
    if (!ctx) return
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
    const base = cssVar('--water-0')
    ctx.fillStyle = base
    ctx.fillRect(0, 0, w, h)
    ctx.font = '11px "Instrument Sans Variable", system-ui, sans-serif'
    const dim = cssVar('--dim')
    const hs = heat.current
    const { view: v, mode: m, gain: g, palette: pal, feedOk } = live.current
    const plotW = Math.max(10, w - AXIS_W - PROFILE_W)
    const plotH = Math.max(10, h - TIME_H)
    geom.current.w = w
    geom.current.h = h
    geom.current.plotW = plotW
    geom.current.plotH = plotH
    if (!hs || hs.columns.length === 0) {
      ctx.fillStyle = dim
      ctx.textAlign = 'center'
      ctx.fillText('Waiting for liquidity data', plotW / 2, plotH / 2)
      return
    }
    const total = hs.columns.length
    const cols = visibleColumns(total, v)
    const last = [...hs.columns].reverse().find((c) => Number.isFinite(c.mid))
    const mid = last?.mid ?? NaN
    if (!Number.isFinite(mid)) return
    const rows = visiblePriceRows(priceIndex(mid, hs.bucket), v)
    geom.current.cols = cols
    geom.current.rows = rows

    // fixed pixel width per column, anchored to the right edge: with little history the older
    // side stays empty instead of stretching a few columns into fat blocks
    const nCols = cols[1] - cols[0]
    const pxPerCol = plotW / Math.max(v.span, nCols, 1)
    const x0 = plotW - nCols * pxPerCol
    geom.current.x0 = x0

    const key = `${hs.version}|${m}|${g}|${pal.bid}|${cols[0]}-${cols[1]}|${rows[0]}-${rows[1]}`
    if (imgCache.current?.key !== key) {
      imgCache.current = { key, img: buildHeatImage(hs, { mode: m, gain: g, palette: pal, priceLo: rows[0], priceHi: rows[1], colFrom: cols[0], colTo: cols[1] }) }
    }
    const img = imgCache.current.img
    if (img.width > 0 && img.height > 0) {
      const o = off.current ?? (off.current = document.createElement('canvas'))
      o.width = img.width
      o.height = img.height
      o.getContext('2d')?.putImageData(new ImageData(img.data as Uint8ClampedArray<ArrayBuffer>, img.width, img.height), 0, 0)
      ctx.imageSmoothingEnabled = false
      ctx.drawImage(o, 0, 0, img.width, img.height, x0, 0, nCols * pxPerCol, plotH)
    }

    const nRows = rows[1] - rows[0] + 1
    const yOfIdx = (idx: number): number => ((rows[1] - idx + 0.5) / nRows) * plotH
    const yOfPrice = (p: number): number => yOfIdx(p / hs.bucket - 0.5)
    const xOfCol = (i: number): number => x0 + (i - cols[0] + 0.5) * pxPerCol

    // mid-price path (broken across gaps)
    ctx.strokeStyle = cssVar('--text')
    ctx.globalAlpha = 0.85
    ctx.lineWidth = 1.25
    ctx.beginPath()
    let pen = false
    for (let i = cols[0]; i < cols[1]; i++) {
      const c = hs.columns[i]
      if (!c || !Number.isFinite(c.mid)) {
        pen = false
        continue
      }
      const x = xOfCol(i)
      const y = yOfPrice(c.mid)
      if (pen) ctx.lineTo(x, y)
      else ctx.moveTo(x, y)
      pen = true
    }
    ctx.stroke()
    ctx.globalAlpha = 1

    // depth profile of the newest column, anchored to the right edge ("now")
    const lastCol = hs.columns[total - 1]
    if (lastCol && !feedOk) {
      // never present the last-known book as "now"
      ctx.fillStyle = cssVar('--water-1')
      ctx.fillRect(plotW, 0, PROFILE_W, plotH)
      ctx.fillStyle = cssVar('--faint')
      ctx.textAlign = 'center'
      ctx.fillText('Feed', plotW + PROFILE_W / 2, plotH / 2 - 6)
      ctx.fillText('paused', plotW + PROFILE_W / 2, plotH / 2 + 8)
    } else if (lastCol) {
      let maxQ = 0
      for (let idx = rows[0]; idx <= rows[1]; idx++) maxQ = Math.max(maxQ, hs.qty(lastCol, 'bid', idx), hs.qty(lastCol, 'ask', idx))
      const x0 = plotW
      ctx.fillStyle = cssVar('--water-1')
      ctx.fillRect(x0, 0, PROFILE_W, plotH)
      const rowH = Math.max(1, plotH / nRows - 0.5)
      for (let idx = rows[0]; idx <= rows[1]; idx++) {
        const b = hs.qty(lastCol, 'bid', idx)
        const a = hs.qty(lastCol, 'ask', idx)
        const q = Math.max(a, b)
        if (q <= 0 || maxQ <= 0) continue
        const len = Math.max(1, (q / maxQ) * (PROFILE_W - 4))
        const [r, gg, bb] = a > b ? pal.ask : pal.bid
        ctx.fillStyle = `rgb(${r},${gg},${bb})`
        ctx.fillRect(x0 + PROFILE_W - len, yOfIdx(idx) - rowH / 2, len, rowH)
      }
      ctx.strokeStyle = cssVar('--line')
      ctx.lineWidth = 1
      ctx.beginPath()
      ctx.moveTo(x0 + 0.5, 0)
      ctx.lineTo(x0 + 0.5, plotH)
      ctx.stroke()
    }

    // price axis
    ctx.fillStyle = dim
    ctx.textAlign = 'left'
    const lo = rows[0] * hs.bucket
    const hi = rows[1] * hs.bucket
    const step = niceStep(hi - lo, Math.max(3, plotH / 46))
    for (let p = Math.ceil(lo / step) * step; p <= hi; p += step) {
      const y = yOfPrice(p)
      ctx.fillText(fmtPrice(p, step < 1 ? 1 : 0), plotW + PROFILE_W + 6, y + 4)
      ctx.fillStyle = cssVar('--line')
      ctx.fillRect(plotW + PROFILE_W, y, 3, 1)
      ctx.fillStyle = dim
    }
    // current mid marker (only while the feed is live)
    if (feedOk) {
      const my = yOfPrice(mid)
      ctx.fillStyle = cssVar('--text')
      ctx.fillRect(plotW + PROFILE_W, my - 8, AXIS_W, 16)
      ctx.fillStyle = base
      ctx.textAlign = 'left'
      ctx.fillText(fmtPrice(mid, 1), plotW + PROFILE_W + 6, my + 4)
    }

    // time axis
    ctx.fillStyle = dim
    ctx.textAlign = 'center'
    const every = Math.max(1, Math.ceil(84 / pxPerCol))
    for (let i = cols[0]; i < cols[1]; i++) {
      if ((hs.columns[i]?.t ?? 0) / hs.colMs % every !== 0) continue
      const c = hs.columns[i]
      if (c) ctx.fillText(fmtTime(c.t, hs.colMs < 60_000), xOfCol(i), plotH + 15)
    }
  }, [])

  const requestDraw = useCallback(() => {
    if (!raf.current) raf.current = requestAnimationFrame(draw)
  }, [draw])

  // keep the draw loop's inputs current (runs after every render, before the redraw below)
  useEffect(() => {
    live.current = { view: eff, mode, gain, palette, feedOk: gate.ok }
  })
  useEffect(() => {
    requestDraw()
  }, [eff.span, eff.pan, eff.halfRows, eff.shift, mode, gain, palette, columns, gate.ok, requestDraw])

  // size changes
  useEffect(() => {
    const el = wrap.current
    if (!el) return
    const ro = new ResizeObserver(() => requestDraw())
    ro.observe(el)
    return () => ro.disconnect()
  }, [requestDraw])

  // ----------------------------------------------------------------- the data
  useEffect(() => {
    heat.current = null
    imgCache.current = null
    const ctrl = new AbortController()
    const key = requestKey
    let pending: HeatmapFrame[] | null = []
    let merge = 3
    const colMsLocal = colMs
    const report = (patch: Partial<DataState> = {}) => {
      const hs = heat.current
      const last = hs ? [...hs.columns].reverse().find((c) => Number.isFinite(c.mid)) : undefined
      const info = hs && last ? { columns: hs.columns.length, bucket: hs.bucket, mid: last.mid } : null
      patchData(key, { info, ...patch })
    }
    const ensure = (rawBucket: number): HeatStore => {
      if (!heat.current) heat.current = new HeatStore(rawBucket * merge, colMsLocal)
      return heat.current
    }
    const offHeat = store.on('heat', (f) => {
      if (pending) {
        pending.push(f)
        return
      }
      ensure(f.bucket).addLive(f)
      report()
    })
    ;(async () => {
      const now = Date.now()
      let error: Error | null = null
      try {
        let resp = null
        for (let attempt = 0; attempt < 5; attempt++) {
          try {
            resp = await api.heatmap(symbol, now - rangeSec * 1000, now, colMsLocal / 1000, merge, ctrl.signal)
            break
          } catch (e) {
            // "too many cells" is a 422: ask for coarser rows and try again
            if (e instanceof ApiError && e.status === 422 && attempt < 4) merge *= 2
            else throw e
          }
        }
        if (ctrl.signal.aborted) return
        if (resp && resp.bucket_size != null && resp.times.length > 0) {
          heat.current = new HeatStore(resp.bucket_size, colMsLocal)
          heat.current.loadHistory(resp)
        }
      } catch (e) {
        if (!ctrl.signal.aborted) error = e instanceof Error ? e : new Error(String(e))
      }
      if (ctrl.signal.aborted) return
      const frames = pending ?? []
      pending = null
      for (const f of frames) ensure(f.bucket).addLive(f)
      report({ loading: false, error })
    })()
    return () => {
      ctrl.abort()
      offHeat()
    }
  }, [store, symbol, rangeSec, colMs, requestKey, patchData])

  // ------------------------------------------------------------- interactions
  const total = columns
  const setSpan = (span: number) => {
    setAutoFit(false)
    setView((v) => ({ ...v, span, pan: clampPan(v.pan, total, span) }))
  }

  useEffect(() => {
    const el = canvas.current
    if (!el) return
    const onWheel = (e: WheelEvent) => {
      e.preventDefault()
      const cur = live.current.view
      const n = heat.current?.columns.length ?? 0
      if (e.shiftKey) {
        setHalfOverride(Math.min(400, Math.max(4, cur.halfRows * Math.exp(e.deltaY * 0.0015))))
      } else {
        const span = zoomSpan(cur.span, e.deltaY, n)
        setAutoFit(false)
        setView((v) => ({ ...v, span, pan: clampPan(v.pan, n, span) }))
      }
    }
    el.addEventListener('wheel', onWheel, { passive: false })
    return () => el.removeEventListener('wheel', onWheel)
  }, [])

  const onPointerDown = (e: React.PointerEvent) => {
    setAutoFit(false)
    ;(e.currentTarget as HTMLElement).setPointerCapture?.(e.pointerId)
    drag.current = { x: e.clientX, y: e.clientY, view: eff }
    setHover(null)
  }
  const onPointerMove = (e: React.PointerEvent) => {
    const g = geom.current
    const hs = heat.current
    const rect = (e.currentTarget as HTMLElement).getBoundingClientRect()
    if (drag.current && hs) {
      const d = drag.current
      const colsPerPx = (d.view.span || 1) / Math.max(1, g.plotW)
      const rowsPerPx = (g.rows[1] - g.rows[0] + 1) / Math.max(1, g.plotH)
      const pan = clampPan(d.view.pan + (e.clientX - d.x) * colsPerPx, hs.columns.length, d.view.span)
      setView({ ...d.view, pan, shift: d.view.shift + (e.clientY - d.y) * rowsPerPx })
      return
    }
    if (!hs) return
    const x = e.clientX - rect.left
    const y = e.clientY - rect.top
    const hit = cellAt(hs, x - g.x0, y, g.plotW - g.x0, g.plotH, g.cols, g.rows)
    setHover(hit ? { x, y, hit, plotW: g.plotW } : null)
  }
  const onPointerUp = () => {
    drag.current = null
  }
  const reset = () => {
    setAutoFit(true)
    setHalfOverride(null)
    setView((v) => ({ ...v, pan: 0, shift: 0 }))
  }
  const onKey = (e: React.KeyboardEvent) => {
    const k = e.key
    const panBy = (cols: number) => {
      setAutoFit(false)
      setView({ ...eff, pan: clampPan(eff.pan + cols, total, eff.span) })
    }
    if (k === 'ArrowLeft') panBy(Math.max(1, eff.span / 10))
    else if (k === 'ArrowRight') panBy(-Math.max(1, eff.span / 10))
    else if (k === 'ArrowUp') setView((v) => ({ ...v, shift: v.shift + eff.halfRows / 5 }))
    else if (k === 'ArrowDown') setView((v) => ({ ...v, shift: v.shift - eff.halfRows / 5 }))
    else if (k === '+' || k === '=') setSpan(zoomSpan(eff.span, -200, total))
    else if (k === '-') setSpan(zoomSpan(eff.span, 200, total))
    else if (k === 'Home' || k === 'End' || k === '0') reset()
    else return
    e.preventDefault()
  }

  const following = eff.pan < 0.5
  const summary = `Liquidity heatmap for ${symbol}. Time runs left to right, price runs bottom to top. Brighter cells mean more displayed size. ${d.info ? `Latest mid price ${fmtPrice(d.info.mid, 1)}.` : 'No data yet.'}`

  return (
    <Panel
      title="Liquidity heatmap"
      className="min-h-[360px]"
      actions={
        <>
          {!gate.ok && <span role="status" className="text-xs text-warn">Live updates paused</span>}
          <div className="seg" role="group" aria-label="Heatmap view">
            {MODES.map((m) => (
              <button key={m.id} type="button" title={m.hint} aria-pressed={mode === m.id} onClick={() => setMode(m.id)}>{m.label}</button>
            ))}
          </div>
          <label className="flex items-center gap-1 text-dim">
            <span className="sr-only">History</span>
            <select className="ctl" aria-label="History shown" value={rangeSec} onChange={(e) => { setAutoFit(true); setView((v) => ({ ...v, pan: 0, shift: 0 })); setRangeSec(Number(e.target.value)) }}>
              {RANGES.map((r) => <option key={r.sec} value={r.sec}>{r.label}</option>)}
            </select>
          </label>
          <label className="flex items-center gap-1 text-dim">
            <span>Depth</span>
            <select className="ctl" aria-label="Price range either side of mid in basis points" value={halfBps} onChange={(e) => setHalfBps(Number(e.target.value))}>
              {HALF_RANGE_BPS.map((b) => <option key={b} value={b}>±{b} bps</option>)}
            </select>
          </label>
          <label className="flex items-center gap-1 text-dim">
            <span>Brightness</span>
            <input type="range" min="0.4" max="2.5" step="0.1" value={gain} onChange={(e) => setGain(Number(e.target.value))} aria-label="Brightness" className="w-20 accent-[var(--bid)]" />
          </label>
        </>
      }
    >
      <div className="flex min-h-0 flex-1 flex-col">
        {d.error && <ErrorNotice title="Heatmap history could not be loaded" message={`${d.error.message}. Live columns will still appear as they arrive.`} onRetry={() => setReloadKey((k) => k + 1)} />}
        <div ref={wrap} className="relative min-h-[260px] flex-1 touch-none">
          <canvas
            ref={canvas}
            tabIndex={0}
            role="img"
            aria-label={summary}
            aria-describedby="heatmap-help"
            className="block h-full w-full cursor-crosshair"
            onPointerDown={onPointerDown}
            onPointerMove={onPointerMove}
            onPointerUp={onPointerUp}
            onPointerLeave={() => { onPointerUp(); setHover(null) }}
            onDoubleClick={reset}
            onKeyDown={onKey}
          />
          {d.loading && <p role="status" className="pointer-events-none absolute left-3 top-3 text-dim">Loading history</p>}
          {hover && (
            <div
              role="tooltip"
              className="pointer-events-none absolute z-10 rounded border border-line bg-water-1 px-2 py-1.5 text-xs"
              style={{ left: Math.min(hover.x + 12, hover.plotW - 150), top: Math.max(4, hover.y - 8) }}
            >
              <p className="num font-semibold">{fmtPrice(hover.hit.price, 1)}</p>
              <p className="num text-dim">{fmtTime(hover.hit.t)}</p>
              <p className="num"><span className="bid">Bid {fmtQty(hover.hit.bidQty)}</span> <span className="ask">Ask {fmtQty(hover.hit.askQty)}</span></p>
            </div>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1 border-t border-line-soft px-3 py-1.5 text-xs text-dim">
          <span data-testid="follow-state">{following ? 'Following live' : 'Viewing history'}</span>
          {!following && <button type="button" className="ctl" onClick={reset}>Jump to now</button>}
          <button type="button" className="ctl" onClick={() => setSpan(zoomSpan(eff.span, -300, total))} aria-label="Zoom in on time">Zoom in</button>
          <button type="button" className="ctl" onClick={() => setSpan(zoomSpan(eff.span, 300, total))} aria-label="Zoom out on time">Zoom out</button>
          <span id="heatmap-help" className="text-faint">
            Brighter means more displayed size; the strip on the right is the book now. Displayed liquidity is not executed volume and may be cancelled. Drag to pan, scroll to zoom time, shift+scroll to zoom price, arrow keys when focused.
          </span>
        </div>
      </div>
    </Panel>
  )
}
