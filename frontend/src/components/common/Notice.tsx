import { AlertTriangle, RefreshCw } from 'lucide-react'
import type { ReactNode } from 'react'

export function ErrorNotice({ title, message, onRetry }: { title: string; message?: string; onRetry?: () => void }) {
  return (
    <div role="alert" className="flex items-start gap-3 p-4 text-sm">
      <AlertTriangle size={16} className="mt-0.5 shrink-0 text-warn" aria-hidden />
      <div className="min-w-0">
        <p className="font-semibold">{title}</p>
        {message && <p className="mt-0.5 text-dim break-words">{message}</p>}
        {onRetry && (
          <button type="button" onClick={onRetry} className="ctl mt-2 inline-flex items-center gap-1.5">
            <RefreshCw size={12} aria-hidden /> Try again
          </button>
        )}
      </div>
    </div>
  )
}

export function Skeleton({ lines = 3, label = 'Loading' }: { lines?: number; label?: string }) {
  return (
    <div role="status" aria-label={label} className="space-y-2 p-4">
      {Array.from({ length: lines }, (_, i) => (
        <div key={i} className="breathe h-3 rounded bg-water-2" style={{ width: `${88 - ((i * 17) % 40)}%` }} />
      ))}
      <span className="sr-only">{label}</span>
    </div>
  )
}

export function Empty({ children }: { children: ReactNode }) {
  return <p className="p-4 text-sm text-dim">{children}</p>
}
