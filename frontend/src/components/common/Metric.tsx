import type { ReactNode } from 'react'

export function Metric({ label, children, hint, size = 'md' }: { label: string; children: ReactNode; hint?: string; size?: 'md' | 'lg' }) {
  return (
    <div className="min-w-0" title={hint}>
      <dt className="text-xs text-dim">{label}</dt>
      <dd className={`m-0 num truncate ${size === 'lg' ? 'text-[26px] font-semibold leading-8' : 'text-[15px] font-medium leading-6'}`}>{children}</dd>
    </div>
  )
}
