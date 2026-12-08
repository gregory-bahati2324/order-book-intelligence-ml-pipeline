/** Pure model for the liquidity heatmap (no DOM, no React).
 *
 *  A heatmap is a time x price grid of *displayed* quantity. Columns are time buckets
 *  (`colMs` wide); rows are price buckets of `bucket` price units. Each column stores
 *  sparse bid and ask cells keyed by integer price index = floor(price / bucket).
 *
 *  History (REST) and live (WebSocket) data merge into one store; overlapping history is
 *  never double counted. Displayed liquidity is not executed volume and may be cancelled.
 */
import type { HeatmapFrame, HeatmapResponse } from '@/types/market'

export interface HeatColumn {
  t: number // bucket start, ms
  mid: number
  bid: Map<number, number> // price index -> summed qty (divide by n for the mean)
  ask: Map<number, number>
  n: number // samples accumulated
  /** 'gap' marks a time bucket with no data (drawn empty, never interpolated) */
  source: 'history' | 'live' | 'gap'
}

export type HeatMode = 'both' | 'bid' | 'ask' | 'delta'

export const priceIndex = (price: number, bucket: number): number => Math.floor(Math.round((price / bucket) * 1e6) / 1e6)

export class HeatStore {
  columns: HeatColumn[] = []
  version = 0
  readonly bucket: number
  readonly colMs: number
  readonly maxColumns: number
  private byT = new Map<number, HeatColumn>()

  constructor(bucket: number, colMs: number, maxColumns = 2400) {
    if (!(bucket > 0) || !(colMs > 0)) throw new Error('bucket and colMs must be positive')
    this.bucket = bucket
    this.colMs = colMs
    this.maxColumns = maxColumns
  }

  private bucketT(ts: number): number {
    return Math.floor(ts / this.colMs) * this.colMs
  }

  /** Add one live sample (server bucket may be finer than ours: levels are merged). */
  addLive(f: HeatmapFrame): void {
    const t = this.bucketT(f.ts_ms)
    let col = this.byT.get(t)
    if (col && col.source === 'history') return // never mix live samples into stored means
    if (col && col.source === 'gap') {
      col.source = 'live'
      col.n = 0
    }
    if (!col) {
      col = { t, mid: f.mid, bid: new Map(), ask: new Map(), n: 0, source: 'live' }
      this.insert(col)
    }
    for (const [p, q] of f.bids) this.acc(col.bid, priceIndex(p, this.bucket), q)
    for (const [p, q] of f.asks) this.acc(col.ask, priceIndex(p, this.bucket), q)
    col.mid = f.mid
    col.n += 1
    this.version++
  }

  /** Merge a REST history response (its bucket must equal this store's bucket). */
  loadHistory(r: HeatmapResponse): void {
    if (r.times.length === 0) return
    if (r.bucket_size == null || Math.abs(r.bucket_size - this.bucket) > 1e-9) {
      throw new Error(`history bucket ${r.bucket_size} does not match store bucket ${this.bucket}`)
    }
    const cols = r.times.map((t): HeatColumn => ({
      t: this.bucketT(t),
      mid: NaN,
      bid: new Map(),
      ask: new Map(),
      n: 1,
      source: 'history',
    }))
    for (const [t, m] of r.mid) {
      const i = r.times.indexOf(t)
      if (i >= 0 && cols[i]) cols[i].mid = m
    }
    for (const [ti, pi, q] of r.bid) {
      const p = r.prices[pi]
      const c = cols[ti]
      if (p !== undefined && c) c.bid.set(priceIndex(p, this.bucket), q)
    }
    for (const [ti, pi, q] of r.ask) {
      const p = r.prices[pi]
      const c = cols[ti]
      if (p !== undefined && c) c.ask.set(priceIndex(p, this.bucket), q)
    }
    for (const c of cols) {
      const existing = this.byT.get(c.t)
      if (existing) {
        if (existing.source === 'live') continue // live data already there is fresher and complete
        this.columns[this.columns.indexOf(existing)] = c
        this.byT.set(c.t, c)
      } else {
        this.insert(c)
      }
    }
    this.fillGaps()
    this.version++
  }

  clear(): void {
    this.columns = []
    this.byT.clear()
    this.version++
  }

  private acc(m: Map<number, number>, idx: number, q: number): void {
    m.set(idx, (m.get(idx) ?? 0) + q)
  }

  private gapColumn(t: number): HeatColumn {
    return { t, mid: NaN, bid: new Map(), ask: new Map(), n: 1, source: 'gap' }
  }

  /** Insert explicit empty columns for missing time buckets so time is never compressed. */
  private fillGaps(): void {
    if (this.columns.length < 2) return
    const out: HeatColumn[] = []
    let prev: HeatColumn | undefined
    for (const c of this.columns) {
      if (prev) {
        const missing = Math.min(Math.floor((c.t - prev.t) / this.colMs) - 1, this.maxColumns)
        for (let i = missing; i >= 1; i--) {
          const g = this.gapColumn(c.t - i * this.colMs)
          this.byT.set(g.t, g)
          out.push(g)
        }
      }
      out.push(c)
      prev = c
    }
    this.columns = out.length > this.maxColumns ? out.slice(out.length - this.maxColumns) : out
    this.byT = new Map(this.columns.map((c) => [c.t, c]))
  }

  private insert(col: HeatColumn): void {
    this.byT.set(col.t, col)
    const last = this.columns[this.columns.length - 1]
    if (!last || col.t > last.t) {
      const missing = last ? Math.min(Math.floor((col.t - last.t) / this.colMs) - 1, this.maxColumns) : 0
      for (let i = missing; i >= 1; i--) {
        const g = this.gapColumn(col.t - i * this.colMs)
        this.byT.set(g.t, g)
        this.columns.push(g)
      }
      this.columns.push(col)
    } else {
      let i = this.columns.length - 1
      while (i >= 0 && (this.columns[i]?.t ?? 0) > col.t) i--
      this.columns.splice(i + 1, 0, col)
    }
    while (this.columns.length > this.maxColumns) {
      const old = this.columns.shift()
      if (old) this.byT.delete(old.t)
    }
  }

  /** Mean displayed quantity at a cell. */
  qty(col: HeatColumn, side: 'bid' | 'ask', idx: number): number {
    const v = (side === 'bid' ? col.bid : col.ask).get(idx)
    return v === undefined ? 0 : v / col.n
  }

  /** Min/max price index with data, over the given column range. */
  priceRange(from = 0, to = this.columns.length): [number, number] | null {
    let lo = Infinity
    let hi = -Infinity
    for (let i = Math.max(0, from); i < Math.min(to, this.columns.length); i++) {
      const c = this.columns[i]
      if (!c) continue
      for (const k of c.bid.keys()) {
        if (k < lo) lo = k
        if (k > hi) hi = k
      }
      for (const k of c.ask.keys()) {
        if (k < lo) lo = k
        if (k > hi) hi = k
      }
    }
    return Number.isFinite(lo) ? [lo, hi] : null
  }
}

// ---------------------------------------------------------------------- colour

export type RGB = [number, number, number]
export interface Palette {
  bid: RGB
  ask: RGB
  add: RGB
  remove: RGB
  base: RGB
}

export const PALETTES: Record<'sonar' | 'classic', Palette> = {
  sonar: { bid: [76, 180, 255], ask: [255, 179, 71], add: [120, 235, 255], remove: [179, 136, 255], base: [13, 27, 38] },
  classic: { bid: [64, 200, 120], ask: [255, 99, 115], add: [120, 235, 160], remove: [255, 210, 90], base: [13, 27, 38] },
}

const mix = (a: RGB, b: RGB, t: number): RGB => [
  a[0] + (b[0] - a[0]) * t,
  a[1] + (b[1] - a[1]) * t,
  a[2] + (b[2] - a[2]) * t,
]

/** 256-step luminous ramp: deep water -> hue -> near-white at the brightest cells. */
export function buildRamp(base: RGB, hue: RGB): Uint8ClampedArray {
  const lut = new Uint8ClampedArray(256 * 3)
  for (let i = 0; i < 256; i++) {
    const t = i / 255
    const c = t < 0.7 ? mix(base, hue, t / 0.7) : mix(hue, [255, 255, 255], ((t - 0.7) / 0.3) * 0.75)
    lut[i * 3] = c[0]
    lut[i * 3 + 1] = c[1]
    lut[i * 3 + 2] = c[2]
  }
  return lut
}

/** Robust intensity scale: the p-th percentile of non-zero cell values, so one huge wall
 *  does not wash out the rest of the map. */
export function percentileScale(values: number[], p = 0.97): number {
  const v = values.filter((x) => x > 0).sort((a, b) => a - b)
  if (v.length === 0) return 1
  return v[Math.min(v.length - 1, Math.floor(p * v.length))] ?? 1
}

export interface ImageOptions {
  mode: HeatMode
  gain: number // >0; higher = brighter
  palette: Palette
  priceLo: number // price index range (inclusive)
  priceHi: number
  colFrom: number // column range [colFrom, colTo)
  colTo: number
}

export interface HeatImage {
  width: number
  height: number
  data: Uint8ClampedArray // RGBA, row 0 = highest price
  scale: number
}

/** Render the visible grid to a 1-pixel-per-cell RGBA image. */
export function buildHeatImage(store: HeatStore, o: ImageOptions): HeatImage {
  const width = Math.max(0, o.colTo - o.colFrom)
  const height = Math.max(0, o.priceHi - o.priceLo + 1)
  const data = new Uint8ClampedArray(width * height * 4)
  const bidRamp = buildRamp(o.palette.base, o.palette.bid)
  const askRamp = buildRamp(o.palette.base, o.palette.ask)
  const addRamp = buildRamp(o.palette.base, o.palette.add)
  const remRamp = buildRamp(o.palette.base, o.palette.remove)

  // pass 1: gather values to find the scale
  const sample: number[] = []
  const val = (ci: number, side: 'bid' | 'ask', idx: number): number => {
    const c = store.columns[ci]
    if (!c) return 0
    const q = store.qty(c, side, idx)
    if (o.mode !== 'delta') return q
    const prev = store.columns[ci - 1]
    // A change is only meaningful between two observed columns: after a data gap (or at the
    // start) everything would look "newly added", which is an artifact, not liquidity.
    if (!prev || prev.source === 'gap' || c.source === 'gap') return 0
    return q - store.qty(prev, side, idx)
  }
  for (let x = 0; x < width; x++) {
    const ci = o.colFrom + x
    const c = store.columns[ci]
    if (!c) continue
    for (const side of ['bid', 'ask'] as const) {
      if ((o.mode === 'bid' && side === 'ask') || (o.mode === 'ask' && side === 'bid')) continue
      for (const idx of (side === 'bid' ? c.bid : c.ask).keys()) {
        if (idx < o.priceLo || idx > o.priceHi) continue
        sample.push(Math.abs(val(ci, side, idx)))
      }
    }
  }
  const scale = percentileScale(sample)
  const gamma = 1.3 / Math.max(0.05, o.gain)

  // pass 2: paint
  const baseR = o.palette.base[0]
  const baseG = o.palette.base[1]
  const baseB = o.palette.base[2]
  for (let i = 0; i < width * height; i++) {
    data[i * 4] = baseR
    data[i * 4 + 1] = baseG
    data[i * 4 + 2] = baseB
    data[i * 4 + 3] = 255
  }
  const put = (x: number, idx: number, ramp: Uint8ClampedArray, v: number): void => {
    const y = o.priceHi - idx
    if (y < 0 || y >= height) return
    const t = Math.min(1, (Math.abs(v) / scale) ** gamma)
    const k = Math.round(t * 255) * 3
    const p = (y * width + x) * 4
    data[p] = ramp[k] ?? 0
    data[p + 1] = ramp[k + 1] ?? 0
    data[p + 2] = ramp[k + 2] ?? 0
  }
  for (let x = 0; x < width; x++) {
    const ci = o.colFrom + x
    const c = store.columns[ci]
    if (!c) continue
    for (const side of ['bid', 'ask'] as const) {
      if ((o.mode === 'bid' && side === 'ask') || (o.mode === 'ask' && side === 'bid')) continue
      for (const idx of (side === 'bid' ? c.bid : c.ask).keys()) {
        if (idx < o.priceLo || idx > o.priceHi) continue
        const v = val(ci, side, idx)
        if (o.mode === 'delta') {
          if (v !== 0) put(x, idx, v > 0 ? addRamp : remRamp, v)
        } else {
          put(x, idx, side === 'bid' ? bidRamp : askRamp, v)
        }
      }
    }
  }
  return { width, height, data, scale }
}

// ------------------------------------------------------------------- view math

export interface HeatView {
  /** visible columns */
  span: number
  /** columns hidden to the right of the window (0 = following live) */
  pan: number
  /** visible price half-range, in price-index rows */
  halfRows: number
  /** manual vertical shift of the window centre, in rows */
  shift: number
}

export function visibleColumns(total: number, v: HeatView): [number, number] {
  const to = Math.max(0, total - Math.max(0, Math.round(v.pan)))
  const from = Math.max(0, to - Math.max(2, Math.round(v.span)))
  return [from, to]
}

export function visiblePriceRows(centerIdx: number, v: HeatView): [number, number] {
  const c = Math.round(centerIdx + v.shift)
  const h = Math.max(4, Math.round(v.halfRows))
  return [c - h, c + h]
}

export function zoomSpan(span: number, deltaY: number, total: number): number {
  const factor = Math.exp(deltaY * 0.0015)
  return Math.min(Math.max(20, span * factor), Math.max(20, total))
}

export function clampPan(pan: number, total: number, span: number): number {
  return Math.min(Math.max(0, pan), Math.max(0, total - span))
}

export interface CellHit {
  col: number
  priceIdx: number
  t: number
  price: number
  bidQty: number
  askQty: number
}

/** Map a pixel inside the plot to the underlying cell (for the tooltip). */
export function cellAt(
  store: HeatStore,
  px: number,
  py: number,
  plotW: number,
  plotH: number,
  cols: [number, number],
  rows: [number, number],
): CellHit | null {
  const w = cols[1] - cols[0]
  const h = rows[1] - rows[0] + 1
  if (w <= 0 || h <= 0 || px < 0 || py < 0 || px >= plotW || py >= plotH) return null
  const col = cols[0] + Math.floor((px / plotW) * w)
  const priceIdx = rows[1] - Math.floor((py / plotH) * h)
  const c = store.columns[col]
  if (!c) return null
  return {
    col,
    priceIdx,
    t: c.t,
    price: priceIdx * store.bucket,
    bidQty: store.qty(c, 'bid', priceIdx),
    askQty: store.qty(c, 'ask', priceIdx),
  }
}

/** Choose how many history columns/rows to request so cells fit the server limit. */
export function historyPlan(rangeSec: number, targetColumns = 600): { intervalS: number; columns: number } {
  const intervalS = Math.max(1, Math.ceil(rangeSec / targetColumns))
  return { intervalS, columns: Math.ceil(rangeSec / intervalS) }
}
