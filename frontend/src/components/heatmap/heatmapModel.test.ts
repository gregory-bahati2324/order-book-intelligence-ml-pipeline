import {
  HeatStore, PALETTES, buildHeatImage, buildRamp, cellAt, clampPan, historyPlan, percentileScale,
  priceIndex, visibleColumns, visiblePriceRows, zoomSpan, type HeatView,
} from '@/components/heatmap/heatmapModel'
import { heatFrame } from '@/test/fakes'
import type { HeatmapResponse } from '@/types/market'

const px = (img: { data: Uint8ClampedArray; width: number }, x: number, y: number) => {
  const p = (y * img.width + x) * 4
  return [img.data[p], img.data[p + 1], img.data[p + 2]]
}

describe('priceIndex', () => {
  it('floors to the bucket and is stable at float boundaries', () => {
    expect(priceIndex(100.3, 0.1)).toBe(1003) // 100.3 / 0.1 = 1002.9999999999999 in IEEE
    expect(priceIndex(100.0, 1)).toBe(100)
    expect(priceIndex(100.99, 1)).toBe(100)
    expect(priceIndex(-0.5, 1)).toBe(-1)
  })
})

describe('HeatStore live data', () => {
  it('averages samples that fall in the same time bucket and merges fine levels', () => {
    const s = new HeatStore(2, 1000) // 2-unit rows, 1 s columns
    s.addLive(heatFrame(1000, [[98, 4], [99, 2]], [[101, 6]])) // 98 -> idx 49; 99 -> idx 49
    s.addLive(heatFrame(1500, [[98, 2], [99, 0]], [[101, 2]]))
    expect(s.columns).toHaveLength(1)
    const c = s.columns[0]!
    expect(c.n).toBe(2)
    expect(s.qty(c, 'bid', 49)).toBeCloseTo((4 + 2 + 2 + 0) / 2) // (98+99 merged) summed, mean over 2 samples
    expect(s.qty(c, 'ask', 50)).toBeCloseTo((6 + 2) / 2)
    s.addLive(heatFrame(2100, [[98, 1]], []))
    expect(s.columns.map((x) => x.t)).toEqual([1000, 2000])
    expect(s.qty(c, 'ask', 99)).toBe(0)
  })

  it('keeps columns ordered, bounded, and counts versions', () => {
    const s = new HeatStore(1, 1000, 5)
    const v0 = s.version
    for (const t of [5000, 1000, 3000, 2000, 4000, 6000, 7000]) s.addLive(heatFrame(t, [[99, 1]], []))
    expect(s.columns.map((c) => c.t)).toEqual([3000, 4000, 5000, 6000, 7000])
    expect(s.version).toBeGreaterThan(v0)
    expect(() => new HeatStore(0, 1000)).toThrow()
  })

  it('reports the populated price range', () => {
    const s = new HeatStore(1, 1000)
    expect(s.priceRange()).toBeNull()
    s.addLive(heatFrame(1000, [[95, 1], [99, 1]], [[101, 1], [108, 1]]))
    expect(s.priceRange()).toEqual([95, 108])
  })
})

describe('HeatStore time gaps', () => {
  it('fills missing buckets with explicit empty columns so time is never compressed', () => {
    const s = new HeatStore(1, 1000)
    s.addLive(heatFrame(1000, [[99, 1]], []))
    s.addLive(heatFrame(5000, [[99, 2]], [])) // 3 buckets missing (2000, 3000, 4000)
    expect(s.columns.map((c) => [c.t, c.source])).toEqual([
      [1000, 'live'], [2000, 'gap'], [3000, 'gap'], [4000, 'gap'], [5000, 'live'],
    ])
    expect(Number.isNaN(s.columns[1]!.mid)).toBe(true)
    expect(s.qty(s.columns[2]!, 'bid', 99)).toBe(0)
  })

  it('a live sample landing in a gap bucket claims it', () => {
    const s = new HeatStore(1, 1000)
    s.addLive(heatFrame(1000, [[99, 1]], []))
    s.addLive(heatFrame(4000, [[99, 2]], []))
    s.addLive(heatFrame(2500, [[99, 7]], [])) // late sample for the 2000 bucket
    const c = s.columns.find((x) => x.t === 2000)!
    expect(c.source).toBe('live')
    expect(s.qty(c, 'bid', 99)).toBe(7)
    expect(s.columns).toHaveLength(4)
  })

  it('history with holes, and history placed before live data, is gap-filled too', () => {
    const s = new HeatStore(1, 1000)
    s.addLive(heatFrame(9000, [[99, 1]], []))
    s.loadHistory({
      symbol: 'X', start_ms: 0, end_ms: 1, interval_s: 1, merge: 1, cells: 2, bucket_size: 1,
      times: [3000, 6000], prices: [99], mid: [], bid: [[0, 0, 4], [1, 0, 5]], ask: [],
    })
    expect(s.columns.map((c) => c.t)).toEqual([3000, 4000, 5000, 6000, 7000, 8000, 9000])
    expect(s.columns.filter((c) => c.source === 'gap')).toHaveLength(4)
  })
})

describe('HeatStore history', () => {
  const hist = (): HeatmapResponse => ({
    symbol: 'BTCUSDT', start_ms: 0, end_ms: 10_000, interval_s: 1, merge: 1, cells: 4, bucket_size: 1,
    times: [1000, 2000], prices: [99, 100, 101],
    mid: [[1000, 100.4], [2000, 100.6]],
    bid: [[0, 0, 5], [1, 1, 7]],
    ask: [[0, 2, 3], [1, 2, 4]],
  })

  it('rebuilds columns from the sparse response', () => {
    const s = new HeatStore(1, 1000)
    s.loadHistory(hist())
    expect(s.columns).toHaveLength(2)
    const [a, b] = s.columns
    expect(s.qty(a!, 'bid', 99)).toBe(5)
    expect(s.qty(b!, 'bid', 100)).toBe(7)
    expect(s.qty(b!, 'ask', 101)).toBe(4)
    expect(a!.mid).toBe(100.4)
    expect(a!.source).toBe('history')
  })

  it('rejects history whose bucket does not match, and tolerates empty history', () => {
    const s = new HeatStore(2, 1000)
    expect(() => s.loadHistory(hist())).toThrow(/bucket/)
    s.loadHistory({ ...hist(), times: [], bid: [], ask: [], mid: [], prices: [] })
    expect(s.columns).toHaveLength(0)
  })

  it('never double counts: live columns win over history, live samples never mix into history', () => {
    const s = new HeatStore(1, 1000)
    s.addLive(heatFrame(2000, [[99, 50]], [])) // live column for t=2000
    s.loadHistory(hist())
    expect(s.columns.map((c) => c.source)).toEqual(['history', 'live'])  // adjacent buckets: no gap
    expect(s.qty(s.columns[1]!, 'bid', 99)).toBe(50) // history did not overwrite it
    s.addLive(heatFrame(1200, [[99, 999]], [])) // lands in the history column t=1000
    expect(s.qty(s.columns[0]!, 'bid', 99)).toBe(5) // unchanged
  })
})

describe('image building', () => {
  const store = () => {
    const s = new HeatStore(1, 1000)
    s.addLive(heatFrame(1000, [[99, 10]], [[101, 10]]))
    s.addLive(heatFrame(2000, [[99, 1]], [[101, 10]])) // bid at 99 withdrawn from 10 to 1
    return s
  }
  const opts = (mode: 'both' | 'bid' | 'ask' | 'delta') => ({
    mode, gain: 1, palette: PALETTES.sonar, priceLo: 98, priceHi: 102, colFrom: 0, colTo: 2,
  })

  it('maps price to rows (highest price on top) and time to columns', () => {
    const img = buildHeatImage(store(), opts('both'))
    expect([img.width, img.height]).toEqual([2, 5])
    const base = PALETTES.sonar.base
    expect(px(img, 0, 0)).toEqual(base) // 102: empty
    expect(px(img, 0, 1)).not.toEqual(base) // 101: ask liquidity
    expect(px(img, 0, 3)).not.toEqual(base) // 99: bid liquidity
    expect(px(img, 0, 2)).toEqual(base) // 100: empty
    const b = px(img, 0, 3) as number[]
    const a = px(img, 0, 1) as number[]
    expect(b[2]).toBeGreaterThan(b[0] as number) // bids are blue-ish
    expect(a[0]).toBeGreaterThan(a[2] as number) // asks are amber-ish
  })

  it('shows more intensity for more displayed quantity', () => {
    const img = buildHeatImage(store(), opts('bid'))
    const bright = (x: number) => (px(img, x, 3) as number[]).reduce((a, b) => a + b, 0)
    expect(bright(0)).toBeGreaterThan(bright(1)) // 10 > 1
    expect(px(img, 0, 1)).toEqual(PALETTES.sonar.base) // asks hidden in bid-only mode
  })

  it('delta mode paints withdrawals in the removal hue and additions in the add hue', () => {
    const img = buildHeatImage(store(), opts('delta'))
    expect(px(img, 0, 3)).toEqual(PALETTES.sonar.base) // first column has no previous: no delta
    const w = px(img, 1, 3) as number[]
    expect(w[0]).toBeGreaterThan(w[1] as number) // violet: red+blue dominate green
    expect(px(img, 1, 1)).toEqual(PALETTES.sonar.base) // unchanged ask: nothing
  })

  it('delta mode shows nothing across a data gap (no false "everything was added")', () => {
    const s = new HeatStore(1, 1000)
    s.addLive(heatFrame(1000, [[99, 10]], [[101, 10]]))
    s.addLive(heatFrame(4000, [[99, 10]], [[101, 10]])) // two gap columns in between
    const img = buildHeatImage(s, { ...opts('delta'), colFrom: 0, colTo: 4 })
    const base = PALETTES.sonar.base
    for (let x = 0; x < 4; x++) {
      expect(px(img, x, 3)).toEqual(base)
      expect(px(img, x, 1)).toEqual(base)
    }
  })

  it('handles empty or degenerate ranges', () => {
    const empty = buildHeatImage(new HeatStore(1, 1000), opts('both'))
    expect(empty.width).toBe(2)
    expect(buildHeatImage(store(), { ...opts('both'), colTo: 0 }).width).toBe(0)
    expect(percentileScale([])).toBe(1)
    expect(percentileScale([0, 0, 5, 10, 20])).toBeGreaterThan(0)
    const lut = buildRamp([0, 0, 0], [100, 150, 200])
    expect(lut).toHaveLength(768)
    expect([lut[0], lut[1], lut[2]]).toEqual([0, 0, 0])
    expect(lut[255 * 3]).toBeGreaterThan(200) // brightest step tends to white
  })

  it('a robust scale keeps one huge wall from washing out everything else', () => {
    const s = new HeatStore(1, 1000)
    const bids: [number, number][] = Array.from({ length: 50 }, (_, i) => [50 + i, 10])
    bids.push([40, 100_000])
    s.addLive(heatFrame(1000, bids, []))
    const img = buildHeatImage(s, { ...opts('bid'), priceLo: 40, priceHi: 99, colFrom: 0, colTo: 1 })
    expect(img.scale).toBeLessThan(1000)
  })
})

describe('view math', () => {
  const v: HeatView = { span: 100, pan: 0, halfRows: 20, shift: 0 }
  it('selects visible columns and price rows', () => {
    expect(visibleColumns(300, v)).toEqual([200, 300])
    expect(visibleColumns(300, { ...v, pan: 50 })).toEqual([150, 250])
    expect(visibleColumns(30, v)).toEqual([0, 30])
    expect(visiblePriceRows(1000, v)).toEqual([980, 1020])
    expect(visiblePriceRows(1000, { ...v, shift: 7.4 })).toEqual([987, 1027])
  })
  it('zooms and clamps', () => {
    expect(zoomSpan(100, -400, 1000)).toBeLessThan(100)
    expect(zoomSpan(100, 400, 1000)).toBeGreaterThan(100)
    expect(zoomSpan(100, 10_000, 500)).toBe(500)
    expect(zoomSpan(100, -10_000, 500)).toBe(20)
    expect(clampPan(-5, 300, 100)).toBe(0)
    expect(clampPan(999, 300, 100)).toBe(200)
  })
  it('hit-tests a pixel to the cell under it', () => {
    const s = new HeatStore(1, 1000)
    s.addLive(heatFrame(1000, [[99, 4]], [[101, 6]]))
    s.addLive(heatFrame(2000, [[99, 8]], [[101, 2]]))
    const cols: [number, number] = [0, 2]
    const rows: [number, number] = [98, 102] // 5 rows
    const plotW = 200
    const plotH = 100
    const hit = cellAt(s, 150, 40, plotW, plotH, cols, rows) // second column, 3rd row from top => idx 100
    expect(hit).toMatchObject({ col: 1, priceIdx: 100, t: 2000, price: 100, bidQty: 0, askQty: 0 })
    const bidHit = cellAt(s, 150, 70, plotW, plotH, cols, rows) // 99
    expect(bidHit?.bidQty).toBe(8)
    expect(cellAt(s, 10, 20, plotW, plotH, cols, rows)).toMatchObject({ priceIdx: 101, askQty: 6 }) // row 2 from top
    expect(cellAt(s, 10, 0, plotW, plotH, cols, rows)?.priceIdx).toBe(102) // very top row
    expect(cellAt(s, -1, 0, plotW, plotH, cols, rows)).toBeNull()
    expect(cellAt(s, 0, 100, plotW, plotH, cols, rows)).toBeNull()
  })
  it('plans history columns', () => {
    expect(historyPlan(300)).toEqual({ intervalS: 1, columns: 300 })
    expect(historyPlan(3600)).toEqual({ intervalS: 6, columns: 600 })
    expect(historyPlan(10_800).intervalS).toBe(18)
  })
})
