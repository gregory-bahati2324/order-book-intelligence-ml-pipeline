import { useId, type ReactNode } from 'react'
import type { Gate } from '@/hooks/useGate'

interface Props {
  title: string
  actions?: ReactNode
  /** When provided and not ok, the body is dimmed and the reason is announced (never stale data). */
  gate?: Gate
  className?: string
  bodyClassName?: string
  children: ReactNode
}

export function Panel({ title, actions, gate, className = '', bodyClassName = '', children }: Props) {
  const id = useId()
  const blocked = gate !== undefined && !gate.ok
  return (
    <section className={`panel ${className}`} aria-labelledby={id}>
      <header className="panel-head">
        <h2 id={id} className="panel-title">{title}</h2>
        <div className="ml-auto flex flex-wrap items-center justify-end gap-x-2 gap-y-1.5">{actions}</div>
      </header>
      <div className={`panel-body ${bodyClassName}`}>
        <div className={blocked ? 'panel-fill invisible pointer-events-none select-none' : 'panel-fill'} aria-hidden={blocked || undefined}>
          {children}
        </div>
        {blocked && (
          <div role="status" className="absolute inset-0 grid place-items-center p-4 text-center">
            <p className="max-w-[30ch] text-dim text-sm">{gate.reason}</p>
          </div>
        )}
      </div>
    </section>
  )
}
