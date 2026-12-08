/** Resilient market WebSocket client.
 *
 *  - Exponential backoff with jitter; the attempt counter resets only after the server's
 *    `hello` (i.e. the connection was actually usable), so a flapping endpoint keeps backing off.
 *  - Heartbeat ping; if nothing at all arrives for `staleMs` the socket is treated as dead
 *    (half-open TCP connections never fire `close`).
 *  - Close code 1008 (policy violation: unknown symbol, protocol error) is final: no retry loop.
 *  - Timers and the WebSocket constructor are injectable so every path is unit-testable.
 */
import { parseFrame } from '@/services/frames'
import type { Channel, ServerFrame } from '@/types/market'

export type ConnectionState = 'idle' | 'connecting' | 'open' | 'reconnecting' | 'rejected' | 'closed'

export interface ConnectionInfo {
  state: ConnectionState
  attempt: number
  nextRetryAt: number | null
  lastCloseCode: number | null
  lastError: string | null
  reconnects: number
}

export interface Subscription {
  channels: Channel[]
  depth: number
  intervalMs: number
}

export interface SocketOptions {
  url: string
  subscription: Subscription
  onFrame: (frame: ServerFrame) => void
  onConnection: (info: ConnectionInfo) => void
  onInvalidFrame?: (raw: unknown) => void
  WebSocketImpl?: typeof WebSocket
  backoff?: { initialMs: number; maxMs: number }
  heartbeatMs?: number
  staleMs?: number
  connectTimeoutMs?: number
  random?: () => number
  now?: () => number
}

export function backoffDelay(attempt: number, initialMs: number, maxMs: number, random: () => number): number {
  const base = Math.min(maxMs, initialMs * 2 ** attempt)
  return Math.round(base * (0.5 + random() / 2)) // jitter in [0.5, 1.0] x base
}

/** ws(s) URL for the market stream, honouring VITE_WS_BASE and the page's own origin. */
export function marketWsUrl(
  symbol: string,
  loc: Pick<Location, 'protocol' | 'host'> = window.location,
  envBase: string | undefined = import.meta.env.VITE_WS_BASE as string | undefined,
): string {
  const base = envBase ?? `${loc.protocol === 'https:' ? 'wss:' : 'ws:'}//${loc.host}`
  return `${base.replace(/\/$/, '')}/ws/v1/market/${encodeURIComponent(symbol)}`
}

const POLICY_VIOLATION = 1008

export class MarketSocket {
  private ws: WebSocket | null = null
  private stopped = true
  private attempt = 0
  private reconnects = 0
  private lastFrameAt = 0
  private retryTimer: ReturnType<typeof setTimeout> | null = null
  private heartbeatTimer: ReturnType<typeof setInterval> | null = null
  private connectTimer: ReturnType<typeof setTimeout> | null = null
  private deadTimer: ReturnType<typeof setTimeout> | null = null
  private info: ConnectionInfo = {
    state: 'idle',
    attempt: 0,
    nextRetryAt: null,
    lastCloseCode: null,
    lastError: null,
    reconnects: 0,
  }
  private readonly opts: Required<Omit<SocketOptions, 'WebSocketImpl' | 'onInvalidFrame'>> &
    Pick<SocketOptions, 'WebSocketImpl' | 'onInvalidFrame'>

  constructor(options: SocketOptions) {
    this.opts = {
      backoff: { initialMs: 1000, maxMs: 15000 },
      heartbeatMs: 10_000,
      staleMs: 25_000,
      connectTimeoutMs: 10_000,
      random: Math.random,
      now: Date.now,
      ...options,
    }
  }

  get connection(): ConnectionInfo {
    return this.info
  }

  start(): void {
    if (!this.stopped) return
    this.stopped = false
    this.open()
  }

  stop(): void {
    this.stopped = true
    this.clearTimers()
    const ws = this.ws
    this.ws = null
    if (ws) {
      ws.onopen = ws.onmessage = ws.onclose = ws.onerror = null
      try {
        ws.close(1000, 'client closing')
      } catch {
        /* already closed */
      }
    }
    this.setInfo({ state: 'closed', nextRetryAt: null })
  }

  setSubscription(sub: Subscription): void {
    this.opts.subscription = sub
    if (this.info.state === 'open') this.sendSubscribe()
  }

  // ------------------------------------------------------------------ internals

  private setInfo(patch: Partial<ConnectionInfo>): void {
    this.info = { ...this.info, attempt: this.attempt, reconnects: this.reconnects, ...patch }
    this.opts.onConnection(this.info)
  }

  private open(): void {
    const Impl = this.opts.WebSocketImpl ?? WebSocket
    this.setInfo({ state: this.reconnects > 0 || this.attempt > 0 ? 'reconnecting' : 'connecting', nextRetryAt: null })
    let ws: WebSocket
    try {
      ws = new Impl(this.opts.url)
    } catch (e) {
      this.setInfo({ lastError: e instanceof Error ? e.message : 'failed to create socket' })
      this.scheduleReconnect()
      return
    }
    this.ws = ws
    this.connectTimer = setTimeout(() => {
      if (this.ws === ws && this.info.state !== 'open') this.forceClose(ws, 'connect timeout')
    }, this.opts.connectTimeoutMs)
    ws.onopen = () => {
      if (this.ws !== ws) return
      this.clearTimer('connectTimer')
      this.lastFrameAt = this.opts.now()
      this.setInfo({ state: 'open', lastError: null })
      this.sendSubscribe()
      this.heartbeatTimer = setInterval(() => this.beat(ws), this.opts.heartbeatMs)
    }
    ws.onmessage = (ev: MessageEvent) => {
      if (this.ws !== ws) return
      this.lastFrameAt = this.opts.now()
      const frame = parseFrame(ev.data)
      if (frame === null) {
        this.opts.onInvalidFrame?.(ev.data)
        return
      }
      if (frame.type === 'hello') {
        this.attempt = 0 // the connection was usable: restart the backoff ladder
        this.setInfo({ attempt: 0 })
      }
      this.opts.onFrame(frame)
    }
    ws.onerror = () => {
      /* a close event always follows; reconnection is handled there */
    }
    ws.onclose = (ev: CloseEvent) => this.handleClose(ws, ev.code, ev.reason)
  }

  private sendSubscribe(): void {
    const s = this.opts.subscription
    this.send({ op: 'subscribe', channels: s.channels, depth: s.depth, interval_ms: s.intervalMs })
  }

  private send(msg: unknown): void {
    const ws = this.ws
    if (ws && ws.readyState === 1) ws.send(JSON.stringify(msg))
  }

  private beat(ws: WebSocket): void {
    if (this.ws !== ws) return
    if (this.opts.now() - this.lastFrameAt > this.opts.staleMs) {
      this.forceClose(ws, 'stale: no data from server')
      return
    }
    this.send({ op: 'ping' })
  }

  /** Close a socket that may never emit `close` (half-open): fall back to handling it ourselves. */
  private forceClose(ws: WebSocket, reason: string): void {
    this.setInfo({ lastError: reason })
    try {
      ws.close(4000, reason)
    } catch {
      /* ignore */
    }
    this.deadTimer = setTimeout(() => {
      if (this.ws === ws) this.handleClose(ws, 4000, reason)
    }, 2000)
  }

  private handleClose(ws: WebSocket, code: number, reason: string): void {
    if (this.ws !== ws) return
    this.ws = null
    this.clearTimers()
    if (this.stopped) {
      this.setInfo({ state: 'closed' })
      return
    }
    this.setInfo({ lastCloseCode: code, lastError: reason || this.info.lastError })
    if (code === POLICY_VIOLATION) {
      this.stopped = true
      this.setInfo({ state: 'rejected', nextRetryAt: null, lastError: reason || 'rejected by server' })
      return
    }
    this.scheduleReconnect()
  }

  private scheduleReconnect(): void {
    const delay = backoffDelay(this.attempt, this.opts.backoff.initialMs, this.opts.backoff.maxMs, this.opts.random)
    this.attempt += 1
    this.reconnects += 1
    this.setInfo({ state: 'reconnecting', nextRetryAt: this.opts.now() + delay })
    this.retryTimer = setTimeout(() => {
      this.retryTimer = null
      if (!this.stopped) this.open()
    }, delay)
  }

  private clearTimer(name: 'retryTimer' | 'heartbeatTimer' | 'connectTimer' | 'deadTimer'): void {
    const t = this[name]
    if (t !== null) {
      if (name === 'heartbeatTimer') clearInterval(t as ReturnType<typeof setInterval>)
      else clearTimeout(t as ReturnType<typeof setTimeout>)
      this[name] = null
    }
  }

  private clearTimers(): void {
    this.clearTimer('retryTimer')
    this.clearTimer('heartbeatTimer')
    this.clearTimer('connectTimer')
    this.clearTimer('deadTimer')
  }
}
