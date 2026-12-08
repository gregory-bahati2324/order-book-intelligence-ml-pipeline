import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import App from '@/App'
import { FakeWebSocket, analyticsFrame, bookFrame, heatFrame, statusFrame } from '@/test/fakes'

// Charts need a real canvas/WebGL surface; the chart library is exercised in the browser.
vi.mock('lightweight-charts', () => {
  const series = () => ({ setData: vi.fn(), update: vi.fn(), applyOptions: vi.fn(), createPriceLine: () => ({ applyOptions: vi.fn() }) })
  return {
    createChart: () => ({
      addSeries: series, panes: () => [{ setHeight: vi.fn() }, { setHeight: vi.fn() }, { setHeight: vi.fn() }],
      timeScale: () => ({ fitContent: vi.fn() }), remove: vi.fn(),
    }),
    CandlestickSeries: {}, LineSeries: {}, HistogramSeries: {},
    ColorType: { Solid: 'solid' }, CrosshairMode: { Normal: 0 }, LineStyle: { Dashed: 2, Solid: 0 },
  }
})

type Route = (url: URL) => { status?: number; body: unknown } | undefined
let routes: Route[] = []
const fetchCalls: URL[] = []

const json = (body: unknown, status = 200) => ({ status, body })
const SYMBOLS = { exchange: 'binance_usdm', data_source: 'live', symbols: [
  { symbol: 'BTCUSDT', sync_state: 'synced', book_valid: true, ws_connected: true },
  { symbol: 'ETHUSDT', sync_state: 'synced', book_valid: true, ws_connected: true },
] }
const MODELS = { models: [], status: 'no_models_registered', disclaimer: '' }

function installFetch(extra: Route[] = []) {
  routes = [
    ...extra,
    (u) => (u.pathname.endsWith('/market/symbols') ? json(SYMBOLS) : undefined),
    (u) => (u.pathname.endsWith('/models') ? json(MODELS) : undefined),
    (u) => (u.pathname.includes('/market/heatmap/') ? json({ symbol: 'BTCUSDT', start_ms: 0, end_ms: 1, interval_s: 1, merge: 1, cells: 0, bucket_size: null, times: [], prices: [], mid: [], bid: [], ask: [] }) : undefined),
    (u) => (u.pathname.includes('/market/history/') ? json({ symbol: 'BTCUSDT', kind: 'candles', start_ms: 0, end_ms: 1, count: 0, truncated: false, data: [] }) : undefined),
  ]
  vi.stubGlobal('fetch', vi.fn(async (input: string) => {
    const url = new URL(input, 'http://localhost')
    fetchCalls.push(url)
    for (const r of routes) {
      const hit = r(url)
      if (hit) return new Response(JSON.stringify(hit.body), { status: hit.status ?? 200 })
    }
    return new Response('{}', { status: 404 })
  }))
}

beforeEach(() => {
  FakeWebSocket.reset()
  fetchCalls.length = 0
  vi.stubGlobal('WebSocket', FakeWebSocket)
  installFetch()
})
afterEach(() => vi.unstubAllGlobals())

async function goLive(symbol = 'BTCUSDT') {
  const ws = await waitFor(() => {
    const w = FakeWebSocket.instances.filter((i) => i.url.endsWith(`/${symbol}`) && i.readyState !== 3).at(-1)
    if (!w) throw new Error('no socket yet')
    return w
  })
  act(() => { ws.open(); ws.message({ type: 'hello', symbol, limits: { max_depth: 25, min_interval_ms: 50, max_inbound_per_s: 20 }, notice: '' }) })
  act(() => {
    ws.message({ ...statusFrame(true), symbol })
    ws.message({ ...bookFrame(), symbol })
    ws.message({ ...analyticsFrame(), symbol })
  })
  return ws
}

describe('App', () => {
  it('renders without crashing and connects to the market stream for the selected symbol', async () => {
    render(<App />)
    expect(screen.getByRole('heading', { level: 1 })).toHaveTextContent('Order book intelligence')
    const ws = await waitFor(() => FakeWebSocket.last())
    expect(ws.url).toMatch(/\/ws\/v1\/market\/BTCUSDT$/)
    expect(screen.getAllByRole('status').some((e) => /Connecting/.test(e.textContent ?? ''))).toBe(true)
  })

  it('goes live: status, summary strip, order book and analytics all reflect valid frames', async () => {
    render(<App />)
    const ws = await goLive()
    expect(ws.sent[0]).toMatchObject({ op: 'subscribe', channels: expect.arrayContaining(['book', 'analytics', 'heatmap', 'trades', 'status']) })
    await waitFor(() => expect(screen.getAllByRole('status').some((e) => /Live, book synchronized/.test(e.textContent ?? ''))).toBe(true))
    const summary = screen.getByLabelText('Market summary')
    expect(within(summary).getByText('Best bid').parentElement!.querySelector('dd')).toHaveTextContent('100.0')
    expect(within(screen.getByRole('table', { name: 'Order book levels' })).getAllByRole('row').length).toBeGreaterThan(5)
    expect(screen.getByText('Buying pressure rising')).toBeInTheDocument()
  })

  it('shows a clear banner when the backend is serving a simulated feed', async () => {
    installFetch([(u) => (u.pathname.endsWith('/market/symbols') ? json({ ...SYMBOLS, data_source: 'simulated' }) : undefined)])
    render(<App />)
    expect(await screen.findByText(/Simulated feed\. Everything shown is synthetic/)).toBeInTheDocument()
  })

  it('does not show a banner for live data', async () => {
    render(<App />)
    await goLive()
    expect(screen.queryByText(/Simulated feed/)).not.toBeInTheDocument()
  })

  it('on connection loss, removes all numbers immediately and says it is reconnecting, then recovers', async () => {
    render(<App />)
    const ws = await goLive()
    act(() => ws.serverClose(1006))
    await waitFor(() => expect(screen.getAllByRole('status').some((e) => /Reconnecting/.test(e.textContent ?? ''))).toBe(true))
    expect(screen.queryByRole('table', { name: 'Order book levels' })?.textContent ?? '').not.toContain('100.1')
    const summary = screen.getByLabelText('Market summary')
    expect(within(summary).getByText('Best bid').parentElement!.querySelector('dd')).toHaveTextContent('—')
    // the client opens a new socket after the backoff and shows data again once it is valid
    const ws2 = await waitFor(() => {
      const w = FakeWebSocket.instances.at(-1)!
      if (w === ws) throw new Error('still the old socket')
      return w
    }, { timeout: 3000 })
    act(() => { ws2.open(); ws2.message({ type: 'hello', symbol: 'BTCUSDT', limits: { max_depth: 25, min_interval_ms: 50, max_inbound_per_s: 20 }, notice: '' }); ws2.message(statusFrame(true)); ws2.message(bookFrame()) })
    await waitFor(() => expect(screen.getAllByRole('status').some((e) => /Live, book synchronized/.test(e.textContent ?? ''))).toBe(true))
  })

  it('shows a book-not-valid state (and never the book) while the server reports a sequence gap', async () => {
    render(<App />)
    const ws = await goLive()
    act(() => ws.message(statusFrame(false, 'invalid')))
    await waitFor(() => expect(screen.getAllByRole('status').some((e) => /Sequence gap/.test(e.textContent ?? ''))).toBe(true))
    expect(screen.queryByText('Buying pressure rising')).not.toBeInTheDocument()
    act(() => ws.message(bookFrame())) // a misbehaving server: ignored
    expect(screen.queryByRole('table', { name: 'Order book levels' })?.textContent ?? '').not.toContain('100.1')
  })

  it('stops retrying and says why when the server rejects the connection', async () => {
    render(<App />)
    const ws = await waitFor(() => FakeWebSocket.last())
    act(() => ws.serverClose(1008, 'unknown symbol'))
    await waitFor(() => expect(screen.getAllByRole('status').some((e) => /Rejected by server/.test(e.textContent ?? ''))).toBe(true))
    const n = FakeWebSocket.instances.length
    await new Promise((r) => setTimeout(r, 1300))
    expect(FakeWebSocket.instances.length).toBe(n)
  })

  it('shows an explicit error (not blank panels) when the REST service is unreachable, and can retry', async () => {
    installFetch([() => ({ status: 500, body: { detail: 'boom' } })])
    render(<App />)
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent(/Cannot reach the market data service/)
    installFetch()
    await userEvent.click(screen.getByRole('button', { name: /Try again/ }))
    await waitFor(() => expect(screen.queryByText(/Cannot reach the market data service/)).not.toBeInTheDocument())
  })

  it('switching symbol closes the old stream and opens one for the new symbol; late frames are ignored', async () => {
    render(<App />)
    const btc = await goLive('BTCUSDT')
    await waitFor(() => expect(screen.getByLabelText('Symbol')).toHaveTextContent('ETHUSDT'))
    await userEvent.selectOptions(screen.getByLabelText('Symbol'), 'ETHUSDT')
    const eth = await waitFor(() => {
      const w = FakeWebSocket.instances.find((i) => i.url.endsWith('/ETHUSDT'))
      if (!w) throw new Error('no ETH socket')
      return w
    })
    expect(btc.closedWith).not.toBeNull()
    expect(localStorage.getItem('obis.symbol')).toBe('ETHUSDT')
    act(() => { eth.open(); eth.message(statusFrame(true)) })
    act(() => eth.message({ ...bookFrame({ symbol: 'BTCUSDT' }) })) // stale BTC frame on the ETH stream
    expect(screen.queryByRole('table', { name: 'Order book levels' })?.textContent ?? '').not.toContain('100.1')
  })

  it('lets the user hide panels via Layout, and remembers the choice', async () => {
    render(<App />)
    await goLive()
    expect(screen.getByRole('region', { name: 'Order book' })).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: /Layout/ }))
    await userEvent.click(screen.getByRole('checkbox', { name: 'Order book' }))
    expect(screen.queryByRole('region', { name: 'Order book' })).not.toBeInTheDocument()
    expect(JSON.parse(localStorage.getItem('obis.settings.v1')!).panels.ladder).toBe(false)
    await userEvent.click(screen.getByRole('button', { name: 'Heatmap focus' }))
    expect(screen.queryByRole('region', { name: 'Trades' })).not.toBeInTheDocument()
    expect(screen.getByRole('region', { name: 'Liquidity heatmap' })).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Green and red' }))
    expect(document.documentElement.dataset.scheme).toBe('classic')
  })

  it('requests heatmap history and retries with coarser rows when the server says there are too many cells', async () => {
    const attempts: string[] = []
    installFetch([(u) => {
      if (!u.pathname.includes('/market/heatmap/')) return undefined
      attempts.push(u.searchParams.get('merge')!)
      return attempts.length < 3 ? json({ detail: '200000 cells exceeds the limit; raise interval_s or merge' }, 422) : undefined
    }])
    render(<App />)
    await waitFor(() => expect(attempts).toEqual(['3', '6', '12']))
  })

  it('shows the failure (not an empty map) when heatmap history cannot be loaded, and still accepts live columns', async () => {
    installFetch([(u) => (u.pathname.includes('/market/heatmap/') ? json({ detail: 'nope' }, 500) : undefined)])
    render(<App />)
    const ws = await goLive()
    expect(await screen.findByText(/Heatmap history could not be loaded/)).toBeInTheDocument()
    act(() => ws.message(heatFrame(Date.now(), [[99, 2]], [[101, 3]])))
    expect(screen.getByRole('region', { name: 'Liquidity heatmap' })).toBeInTheDocument()
  })

  it('always shows the research disclaimer', async () => {
    render(<App />)
    expect(screen.getByText(/not investment advice and do not place orders/)).toBeInTheDocument()
  })
})
