import { act, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { FlowPanel } from '@/components/analytics/FlowPanel'
import { LiquidityPanel } from '@/components/analytics/LiquidityPanel'
import { PressurePanel } from '@/components/analytics/PressurePanel'
import { StatusPill } from '@/components/common/StatusPill'
import { OrderBookLadder } from '@/components/orderbook/OrderBookLadder'
import { TradeTape } from '@/components/orderbook/TradeTape'
import { PredictionPanel } from '@/components/predictions/PredictionPanel'
import { StatStrip } from '@/layouts/StatStrip'
import { MarketStore } from '@/services/store'
import { analyticsFrame, bookFrame, statusFrame } from '@/test/fakes'
import { OPEN, liveStore, renderWithStore } from '@/test/render'
import type { ModelsResponse } from '@/types/market'

const reconnecting = { ...OPEN, state: 'reconnecting' as const, attempt: 2, nextRetryAt: Date.now() + 4000 }

describe('OrderBookLadder', () => {
  it('shows prices, sizes and cumulative sizes for both sides, and marks large levels', () => {
    renderWithStore(<OrderBookLadder />, liveStore())
    const rows = screen.getAllByRole('row')
    const text = rows.map((r) => r.textContent).join('|')
    expect(text).toContain('100.0')
    expect(text).toContain('100.1')
    expect(text).toContain('12.00') // cumulative at the deepest ask
    expect(screen.getAllByRole('img', { name: 'Large level' })).toHaveLength(2) // one wall per side in the fixture
    expect(screen.getByText(/spread 0\.10/)).toBeInTheDocument()
  })

  it('shows the reason instead of numbers when the book is not valid', () => {
    const s = liveStore()
    s.applyFrame(statusFrame(false, 'invalid'))
    renderWithStore(<OrderBookLadder />, s)
    expect(screen.getByRole('status')).toHaveTextContent(/Sequence gap, resyncing/)
    expect(screen.queryByText(/100\.1/)).toBeNull() // no prices at all, not even dimmed ones
    expect(screen.queryAllByRole('img', { name: 'Large level' })).toHaveLength(0)
  })

  it('lets the user change how many levels are shown', async () => {
    renderWithStore(<OrderBookLadder />, liveStore())
    const before = screen.getAllByRole('row').length
    await userEvent.selectOptions(screen.getByLabelText('Levels per side'), '8')
    expect(screen.getAllByRole('row').length).toBeLessThanOrEqual(before)
  })
})

describe('blocked panels', () => {
  it('hide their content from sight and from assistive tech, and give the reason for each state', () => {
    const cases: [string, (s: MarketStore) => void, RegExp][] = [
      ['reconnecting', (s) => s.setConnection(reconnecting), /Connection lost\. Reconnecting/],
      ['rejected', (s) => s.setConnection({ ...OPEN, state: 'rejected', lastError: 'unknown symbol' }), /rejected the connection: unknown symbol/],
      ['connecting', (s) => s.setConnection({ ...OPEN, state: 'connecting' }), /Connecting to the server/],
      ['syncing', (s) => s.applyFrame(statusFrame(false, 'syncing')), /Synchronizing: the order book is not valid yet/],
    ]
    for (const [, setup, reason] of cases) {
      const s = liveStore()
      setup(s)
      const { container, unmount } = renderWithStore(<OrderBookLadder />, s)
      expect(screen.getByRole('status')).toHaveTextContent(reason)
      const body = container.querySelector('.panel-fill')
      expect(body).not.toBeNull()
      expect(body).toHaveClass('invisible') // layout is kept, content is not shown
      expect(body).toHaveAttribute('aria-hidden', 'true')
      unmount()
    }
  })

  it('show their content normally when the feed is valid', () => {
    const { container } = renderWithStore(<OrderBookLadder />, liveStore())
    const body = container.querySelector('.panel-fill')
    expect(body).not.toHaveClass('invisible')
    expect(body).not.toHaveAttribute('aria-hidden')
    expect(screen.queryByRole('status')).toBeNull()
  })
})

describe('StatusPill', () => {
  it('states the situation in words for every connection state', () => {
    const cases: [ConstructorParameters<typeof MarketStore>[0], (s: MarketStore) => void, RegExp][] = [
      ['BTCUSDT', () => {}, /Connecting/],
      ['BTCUSDT', (s) => { s.setConnection(OPEN) }, /Waiting for data|No data yet/],
      ['BTCUSDT', (s) => { s.setConnection(OPEN); s.applyFrame(statusFrame(true)) }, /Live, book synchronized/],
      ['BTCUSDT', (s) => { s.setConnection(OPEN); s.applyFrame(statusFrame(false, 'syncing')) }, /Synchronizing/],
      ['BTCUSDT', (s) => { s.setConnection(OPEN); s.applyFrame(statusFrame(false, 'invalid')) }, /Sequence gap/],
      ['BTCUSDT', (s) => { s.setConnection(reconnecting) }, /Reconnecting in \d+s \(attempt 2\)/],
      ['BTCUSDT', (s) => { s.setConnection({ ...OPEN, state: 'rejected', lastError: 'unknown symbol' }) }, /Rejected by server/],
    ]
    for (const [sym, setup, re] of cases) {
      const s = new MarketStore(sym)
      setup(s)
      const { unmount } = renderWithStore(<StatusPill />, s)
      expect(screen.getByRole('status')).toHaveTextContent(re)
      unmount()
    }
  })

  it('updates live as the connection drops and recovers', () => {
    const s = liveStore()
    renderWithStore(<StatusPill />, s)
    expect(screen.getByRole('status')).toHaveTextContent('Live')
    act(() => s.setConnection(reconnecting))
    expect(screen.getByRole('status')).toHaveTextContent('Reconnecting')
    act(() => { s.setConnection(OPEN); s.applyFrame(statusFrame(true)) })
    expect(screen.getByRole('status')).toHaveTextContent('Live')
  })
})

describe('StatStrip', () => {
  it('shows live values, and only dashes when data cannot be vouched for', () => {
    const s = liveStore()
    renderWithStore(<StatStrip models={null} />, s)
    const val = (label: string) => screen.getByText(label).parentElement!.querySelector('dd')!.textContent
    expect(val('Best bid')).toBe('100.0')
    expect(val('Best ask')).toBe('100.1')
    expect(val('Imbalance, 5 levels')).toBe('+0.20')
    expect(val('Market pressure')).toContain('Buying')
    act(() => s.setConnection(reconnecting))
    for (const label of ['Best bid', 'Best ask', 'Mid', 'Imbalance, 5 levels', 'Trade delta, 5s']) {
      expect(val(label)).toBe('—')
    }
    expect(val('Market pressure')).not.toContain('Buying')
  })

  it('reports model availability honestly', () => {
    const none: ModelsResponse = { models: [], status: 'no_models_registered', disclaimer: '' }
    renderWithStore(<StatStrip models={none} />, liveStore())
    expect(screen.getByText('None registered')).toBeInTheDocument()
  })
})

describe('analytics panels', () => {
  it('PressurePanel states direction in words, with plain-language signals and a caveat', () => {
    renderWithStore(<PressurePanel />, liveStore())
    expect(screen.getByText('Buying pressure')).toBeInTheDocument()
    expect(screen.getByText('Buying pressure rising')).toBeInTheDocument()
    expect(screen.getByText(/\+0\.42/)).toBeInTheDocument()
    expect(screen.getByText(/not a probability or a trading signal/)).toBeInTheDocument()
  })

  it('PressurePanel handles bearish and unavailable states', () => {
    const s = liveStore()
    s.applyFrame(analyticsFrame({ pressure: { ...analyticsFrame().pressure, direction: 'bearish', score: -0.5, labels: ['bearish', 'ask_absorption'] } }))
    const { unmount } = renderWithStore(<PressurePanel />, s)
    expect(screen.getByText('Selling pressure')).toBeInTheDocument()
    expect(screen.getByText('Buying absorbed by sellers')).toBeInTheDocument()
    unmount()
    const s2 = liveStore()
    s2.applyFrame(statusFrame(false, 'syncing'))
    renderWithStore(<PressurePanel />, s2)
    expect(screen.getByRole('status')).toHaveTextContent(/Synchronizing/)
  })

  it('FlowPanel lists order-flow, delta and microprice readings', () => {
    renderWithStore(<FlowPanel />, liveStore())
    expect(screen.getByText('Cumulative delta')).toBeInTheDocument()
    expect(screen.getByText('+12.500')).toBeInTheDocument()
    expect(screen.getByText('Microprice minus mid')).toBeInTheDocument()
  })

  it('LiquidityPanel shows detections in plain words and warns that size is only displayed', () => {
    const s = liveStore()
    const a = analyticsFrame()
    a.signals.absorption = { side: 'ask_absorption', score: 0.8, dominance: 0.9, volume_multiple: 5, signed_move_bps: 0.1, book_confirmation: true }
    a.signals.sweep = { side: 'buy_sweep', score: 0.7, levels_consumed: 4, move_bps: 2.5, volume_multiple: 3 }
    a.liquidity!.unusual = ['bid_withdrawal_spike']
    a.liquidity!.persistent_bid_walls = [{ price: 99.5, qty: 40, ratio: 5, distance_bps: 50 }]
    s.applyFrame(a)
    renderWithStore(<LiquidityPanel />, s)
    expect(screen.getByText(/not executed volume/)).toBeInTheDocument()
    expect(screen.getByText('Buying absorbed by sellers')).toBeInTheDocument()
    expect(screen.getByText('Buy sweep through the book')).toBeInTheDocument()
    expect(screen.getByText('Unusual bid withdrawals')).toBeInTheDocument()
    expect(screen.getByText(/Bid 99\.5/)).toBeInTheDocument()
  })

  it('LiquidityPanel says so when nothing is detected', () => {
    renderWithStore(<LiquidityPanel />, liveStore())
    expect(screen.getByText('Nothing unusual detected.')).toBeInTheDocument()
    expect(screen.getByText('None at the moment.')).toBeInTheDocument()
  })
})

describe('TradeTape', () => {
  it('lists aggressive trades with direction shown by icon and label, not colour alone', () => {
    const s = liveStore()
    s.applyFrame({ type: 'trades', symbol: 'BTCUSDT', dropped: 3, trades: [
      { id: 1, price: 100, qty: 0.5, side: 'buy', ts_ms: 1_700_000_000_000 },
      { id: 2, price: 99.9, qty: 0.25, side: 'sell', ts_ms: 1_700_000_001_000 },
    ] })
    renderWithStore(<TradeTape />, s)
    const list = screen.getByRole('list', { name: /Recent aggressive trades/ })
    const items = within(list).getAllByRole('listitem')
    expect(items).toHaveLength(2)
    expect(within(items[0]!).getByLabelText('Aggressive sell')).toBeInTheDocument() // newest first
    expect(within(items[1]!).getByLabelText('Aggressive buy')).toBeInTheDocument()
    expect(screen.getByText('3 dropped')).toBeInTheDocument()
  })

  it('shows an explanatory empty state', () => {
    renderWithStore(<TradeTape />, new MarketStore('BTCUSDT'))
    expect(screen.getByText(/appear when the connection is live/)).toBeInTheDocument()
  })
})

describe('PredictionPanel', () => {
  const asyncOf = (over: Partial<Parameters<typeof PredictionPanel>[0]['models']>) => ({
    models: { data: null, error: null, loading: false, reload: () => {}, ...over },
  })
  it('is honest when no model exists', () => {
    renderWithStore(<PredictionPanel {...asyncOf({ data: { models: [], status: 'no_models_registered', disclaimer: '' } })} />, liveStore())
    expect(screen.getByText('No model is registered')).toBeInTheDocument()
    expect(screen.getByText(/not trading advice/)).toBeInTheDocument()
  })
  it('shows loading and error states with a retry', async () => {
    const reload = vi.fn()
    const { unmount } = renderWithStore(<PredictionPanel {...asyncOf({ loading: true })} />, liveStore())
    expect(screen.getByRole('status', { name: 'Loading models' })).toBeInTheDocument()
    unmount()
    renderWithStore(<PredictionPanel {...asyncOf({ error: new Error('Cannot reach the server'), reload })} />, liveStore())
    expect(screen.getByRole('alert')).toHaveTextContent('Cannot reach the server')
    await userEvent.click(screen.getByRole('button', { name: /Try again/ }))
    expect(reload).toHaveBeenCalled()
  })
  it('lists registered models with metrics and says live predictions are not served', () => {
    renderWithStore(<PredictionPanel {...asyncOf({ data: { models: [{ version: 'v3', architecture: 'tcn', horizon_s: 10, metrics: { f1: 0.4123 } }], status: 'ok', disclaimer: '' } })} />, liveStore())
    expect(screen.getByText('v3')).toBeInTheDocument()
    expect(screen.getByText('0.412')).toBeInTheDocument()
    expect(screen.getByText(/Live predictions are not being served/)).toBeInTheDocument()
  })
})

it('book frames that arrive for an invalid book never reach the ladder', () => {
  const s = new MarketStore('BTCUSDT')
  s.setConnection(OPEN)
  s.applyFrame(statusFrame(false, 'syncing'))
  s.applyFrame(bookFrame())
  renderWithStore(<OrderBookLadder />, s)
  expect(screen.queryByText('100.1')).not.toBeInTheDocument()
})
