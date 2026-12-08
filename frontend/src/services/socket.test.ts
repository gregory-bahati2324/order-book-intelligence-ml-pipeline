import { backoffDelay, MarketSocket, marketWsUrl, type ConnectionInfo } from '@/services/socket'
import { FakeWebSocket, bookFrame } from '@/test/fakes'
import type { ServerFrame } from '@/types/market'

const SUB = { channels: ['book', 'status'] as const, depth: 12, intervalMs: 100 }

function make(over: Partial<ConstructorParameters<typeof MarketSocket>[0]> = {}) {
  const frames: ServerFrame[] = []
  const states: ConnectionInfo[] = []
  const invalid: unknown[] = []
  let t = 1_000_000
  const sock = new MarketSocket({
    url: 'ws://x/ws/v1/market/BTCUSDT',
    subscription: { ...SUB, channels: [...SUB.channels] },
    onFrame: (f) => frames.push(f),
    onConnection: (i) => states.push(i),
    onInvalidFrame: (r) => invalid.push(r),
    WebSocketImpl: FakeWebSocket as unknown as typeof WebSocket,
    backoff: { initialMs: 1000, maxMs: 8000 },
    random: () => 1, // no jitter reduction: delay = base
    heartbeatMs: 1000,
    staleMs: 3000,
    connectTimeoutMs: 5000,
    now: () => t,
    ...over,
  })
  return { sock, frames, states, invalid, advance: (ms: number) => { t += ms; vi.advanceTimersByTime(ms) } }
}

beforeEach(() => {
  FakeWebSocket.reset()
  vi.useFakeTimers()
})
afterEach(() => vi.useRealTimers())

describe('backoffDelay / marketWsUrl', () => {
  it('doubles up to the cap and applies jitter within [50%, 100%]', () => {
    expect([0, 1, 2, 3, 4, 10].map((a) => backoffDelay(a, 1000, 8000, () => 1))).toEqual([1000, 2000, 4000, 8000, 8000, 8000])
    expect(backoffDelay(2, 1000, 8000, () => 0)).toBe(2000)
    for (let i = 0; i < 50; i++) {
      const d = backoffDelay(3, 1000, 8000, Math.random)
      expect(d).toBeGreaterThanOrEqual(4000)
      expect(d).toBeLessThanOrEqual(8000)
    }
  })
  it('derives ws/wss from the page origin and honours an explicit base', () => {
    expect(marketWsUrl('BTCUSDT', { protocol: 'http:', host: 'localhost:5173' }, undefined)).toBe('ws://localhost:5173/ws/v1/market/BTCUSDT')
    expect(marketWsUrl('BTCUSDT', { protocol: 'https:', host: 'a.b' }, undefined)).toBe('wss://a.b/ws/v1/market/BTCUSDT')
    expect(marketWsUrl('A B', { protocol: 'http:', host: 'h' }, 'wss://api.example/')).toBe('wss://api.example/ws/v1/market/A%20B')
  })
})

describe('MarketSocket', () => {
  it('connects, subscribes on open, and delivers only valid frames', () => {
    const { sock, frames, states, invalid } = make()
    sock.start()
    expect(states.at(-1)?.state).toBe('connecting')
    const ws = FakeWebSocket.last()
    ws.open()
    expect(states.at(-1)?.state).toBe('open')
    expect(ws.sent[0]).toEqual({ op: 'subscribe', channels: ['book', 'status'], depth: 12, interval_ms: 100 })
    ws.message(bookFrame())
    ws.message('garbage')
    ws.message({ type: 'book', bids: 'nope' })
    expect(frames.map((f) => f.type)).toEqual(['book'])
    expect(invalid).toHaveLength(2)
  })

  it('reconnects with growing backoff and resets the ladder only after a hello', () => {
    const { sock, states, advance } = make()
    sock.start()
    FakeWebSocket.last().serverClose(1006)
    expect(states.at(-1)).toMatchObject({ state: 'reconnecting', attempt: 1 })
    expect(FakeWebSocket.instances).toHaveLength(1)
    advance(999)
    expect(FakeWebSocket.instances).toHaveLength(1)
    advance(1)
    expect(FakeWebSocket.instances).toHaveLength(2) // after 1 s
    FakeWebSocket.last().serverClose(1006) // flapped before any hello: no reset
    advance(1999)
    expect(FakeWebSocket.instances).toHaveLength(2)
    advance(1)
    expect(FakeWebSocket.instances).toHaveLength(3) // after 2 s
    const third = FakeWebSocket.last()
    third.open()
    third.message({ type: 'hello', symbol: 'BTCUSDT' })
    expect(states.at(-1)?.attempt).toBe(0)
    third.serverClose(1006)
    advance(1000)
    expect(FakeWebSocket.instances).toHaveLength(4) // back to the 1 s step
    expect(states.at(-1)?.reconnects).toBeGreaterThanOrEqual(3)
  })

  it('keeps backing off when connections open but die before the server says hello', () => {
    const { sock, states, advance } = make()
    sock.start()
    const waits: number[] = []
    let base = 1_000_000
    for (let i = 0; i < 4; i++) {
      const ws = FakeWebSocket.last()
      ws.open() // the WebSocket handshake succeeded...
      ws.serverClose(1011) // ...but the server never became usable (no hello)
      const wait = (states.at(-1)?.nextRetryAt ?? 0) - base
      waits.push(wait)
      advance(wait)
      base += wait
    }
    expect(waits).toEqual([1000, 2000, 4000, 8000]) // the ladder only resets after a real hello
  })

  it('does not retry after a policy violation (1008) and surfaces the reason', () => {
    const { sock, states, advance } = make()
    sock.start()
    FakeWebSocket.last().serverClose(1008, 'unknown symbol')
    expect(states.at(-1)).toMatchObject({ state: 'rejected', lastCloseCode: 1008, lastError: 'unknown symbol' })
    advance(60_000)
    expect(FakeWebSocket.instances).toHaveLength(1)
  })

  it('retries after capacity (1013) and server shutdown (1001)', () => {
    for (const code of [1013, 1001]) {
      FakeWebSocket.reset()
      const { sock, advance } = make()
      sock.start()
      FakeWebSocket.last().serverClose(code)
      advance(1000)
      expect(FakeWebSocket.instances).toHaveLength(2)
      sock.stop()
    }
  })

  it('pings on the heartbeat and treats a silent connection as dead', () => {
    const { sock, states, advance } = make()
    sock.start()
    const ws = FakeWebSocket.last()
    ws.open()
    advance(1000)
    expect(ws.sent.at(-1)).toEqual({ op: 'ping' })
    ws.message({ type: 'pong' }) // a frame arrives: connection is alive
    advance(2500)
    expect(ws.closedWith).toBeNull()
    advance(1500) // > staleMs since the last frame
    expect(ws.closedWith).toMatchObject({ code: 4000 })
    expect(states.at(-1)?.lastError).toMatch(/stale/)
    // half-open: close() never produces a close event; the client recovers on its own
    advance(2000)
    expect(states.at(-1)?.state).toBe('reconnecting')
    advance(1000)
    expect(FakeWebSocket.instances).toHaveLength(2)
  })

  it('gives up on a connection attempt that never opens', () => {
    const { sock, advance } = make()
    sock.start()
    advance(5000)
    expect(FakeWebSocket.last().closedWith?.reason).toMatch(/timeout/)
    advance(2000)
    advance(1000)
    expect(FakeWebSocket.instances).toHaveLength(2)
  })

  it('survives a constructor that throws and keeps retrying', () => {
    let calls = 0
    class Flaky extends FakeWebSocket {
      constructor(url: string) {
        if (++calls === 1) throw new Error('blocked')
        super(url)
      }
    }
    const { sock, states, advance } = make({ WebSocketImpl: Flaky as unknown as typeof WebSocket })
    sock.start()
    expect(states.at(-1)).toMatchObject({ state: 'reconnecting', lastError: 'blocked' })
    advance(1000)
    expect(FakeWebSocket.instances).toHaveLength(1)
  })

  it('re-sends the subscription when it changes while open, and stop() is final', () => {
    const { sock, states, advance } = make()
    sock.start()
    const ws = FakeWebSocket.last()
    ws.open()
    sock.setSubscription({ channels: ['book'], depth: 5, intervalMs: 250 })
    expect(ws.sent.at(-1)).toEqual({ op: 'subscribe', channels: ['book'], depth: 5, interval_ms: 250 })
    sock.stop()
    expect(states.at(-1)?.state).toBe('closed')
    ws.serverClose(1006) // late event from the old socket is ignored
    advance(60_000)
    expect(FakeWebSocket.instances).toHaveLength(1)
  })

  it('ignores events from a replaced socket', () => {
    const { sock, frames, advance } = make()
    sock.start()
    const old = FakeWebSocket.last()
    old.open()
    old.serverClose(1006)
    advance(1000)
    old.message(bookFrame()) // stale socket speaking after replacement
    expect(frames).toHaveLength(0)
  })
})
