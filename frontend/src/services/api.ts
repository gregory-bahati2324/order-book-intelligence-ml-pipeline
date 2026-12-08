/** Typed REST client with timeouts and explicit error classification. */
import type {
  Candle,
  HealthResponse,
  HeatmapResponse,
  HistoryResponse,
  MidPoint,
  ModelsResponse,
  SymbolsResponse,
} from '@/types/market'

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number | null,
    readonly detail?: unknown,
  ) {
    super(message)
    this.name = 'ApiError'
  }
  /** 503 from the server means "not synchronized": expected, not a failure of the UI. */
  get notReady(): boolean {
    return this.status === 503
  }
}

const BASE = (import.meta.env.VITE_API_BASE as string | undefined) ?? ''

export async function get<T>(path: string, params?: Record<string, string | number | undefined>, signal?: AbortSignal): Promise<T> {
  const qs = new URLSearchParams()
  for (const [k, v] of Object.entries(params ?? {})) if (v !== undefined) qs.set(k, String(v))
  const url = `${BASE}/api/v1${path}${qs.size ? `?${qs}` : ''}`
  const ctrl = new AbortController()
  const timeout = setTimeout(() => ctrl.abort(), 15_000)
  signal?.addEventListener('abort', () => ctrl.abort(), { once: true })
  let res: Response
  try {
    res = await fetch(url, { signal: ctrl.signal, headers: { Accept: 'application/json' } })
  } catch (e) {
    if (signal?.aborted) throw e
    throw new ApiError(e instanceof Error && e.name === 'AbortError' ? 'Request timed out' : 'Cannot reach the server', null)
  } finally {
    clearTimeout(timeout)
  }
  if (!res.ok) {
    let detail: unknown
    try {
      detail = await res.json()
    } catch {
      /* not JSON */
    }
    const d = (detail as { detail?: unknown } | undefined)?.detail
    const msg = typeof d === 'string' ? d : typeof d === 'object' && d !== null && 'error' in d ? String((d as { error: unknown }).error) : `HTTP ${res.status}`
    throw new ApiError(msg, res.status, detail)
  }
  return (await res.json()) as T
}

export const api = {
  symbols: (signal?: AbortSignal) => get<SymbolsResponse>('/market/symbols', undefined, signal),
  health: (signal?: AbortSignal) => get<HealthResponse>('/health', undefined, signal),
  models: (signal?: AbortSignal) => get<ModelsResponse>('/models', undefined, signal),
  candles: (symbol: string, startMs: number, endMs: number, intervalS: number, signal?: AbortSignal) =>
    get<HistoryResponse<Candle>>(`/market/history/${symbol}`, { kind: 'candles', start_ms: startMs, end_ms: endMs, interval_s: intervalS }, signal),
  mid: (symbol: string, startMs: number, endMs: number, intervalS: number, signal?: AbortSignal) =>
    get<HistoryResponse<MidPoint>>(`/market/history/${symbol}`, { kind: 'mid', start_ms: startMs, end_ms: endMs, interval_s: intervalS }, signal),
  heatmap: (symbol: string, startMs: number, endMs: number, intervalS: number, merge: number, signal?: AbortSignal) =>
    get<HeatmapResponse>(`/market/heatmap/${symbol}`, { start_ms: startMs, end_ms: endMs, interval_s: intervalS, merge }, signal),
}
