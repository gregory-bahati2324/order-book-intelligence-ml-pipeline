/** Number/time formatting. All data numerals use tabular figures via CSS (`tabular-nums`). */

const NBSP = '\u00a0'
const MINUS = '\u2212'

export function fmtPrice(v: number | null | undefined, decimals = 1): string {
  if (v == null || !Number.isFinite(v)) return '—'
  return v.toLocaleString('en-US', { minimumFractionDigits: decimals, maximumFractionDigits: decimals })
}

/** Quantity: more decimals for small sizes so 0.002 doesn't read as 0.00. */
export function fmtQty(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v)) return '—'
  const a = Math.abs(v)
  const d = a >= 100 ? 1 : a >= 10 ? 2 : a >= 1 ? 3 : 4
  return v.toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d })
}

export function fmtCompact(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v)) return '—'
  const a = Math.abs(v)
  if (a >= 1e9) return `${(v / 1e9).toFixed(2)}B`
  if (a >= 1e6) return `${(v / 1e6).toFixed(2)}M`
  if (a >= 1e3) return `${(v / 1e3).toFixed(2)}k`
  return v.toFixed(a >= 100 ? 1 : 2)
}

/** Signed value with an explicit sign, e.g. +0.42 / −0.42 (true minus sign). */
export function fmtSigned(v: number | null | undefined, decimals = 2): string {
  if (v == null || !Number.isFinite(v)) return '—'
  const s = Math.abs(v).toFixed(decimals)
  if (Number(s) === 0) return s
  return `${v > 0 ? '+' : MINUS}${s}`
}

export function fmtPct(v: number | null | undefined, decimals = 0): string {
  if (v == null || !Number.isFinite(v)) return '—'
  return `${(v * 100).toFixed(decimals)}%`
}

export function fmtBps(v: number | null | undefined, decimals = 2): string {
  if (v == null || !Number.isFinite(v)) return '—'
  return `${v.toFixed(decimals)}${NBSP}bps`
}

export function fmtTime(ms: number, withSeconds = true): string {
  const d = new Date(ms)
  const p = (n: number) => String(n).padStart(2, '0')
  return withSeconds
    ? `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`
    : `${p(d.getHours())}:${p(d.getMinutes())}`
}

export function fmtDuration(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds < 0) return '—'
  const s = Math.floor(seconds)
  if (s < 60) return `${s}s`
  if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`
  return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`
}

export function clamp(v: number, lo: number, hi: number): number {
  return Math.min(hi, Math.max(lo, v))
}

/** Plain-language labels for backend sync states. */
export const SYNC_LABEL: Record<string, string> = {
  synced: 'Synchronized',
  syncing: 'Synchronizing',
  buffering: 'Waiting for snapshot',
  invalid: 'Sequence gap, resyncing',
  disconnected: 'Exchange disconnected',
  unknown: 'No data yet',
}
