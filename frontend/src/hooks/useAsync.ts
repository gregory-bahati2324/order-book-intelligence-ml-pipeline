import { useCallback, useEffect, useEffectEvent, useState } from 'react'

export interface AsyncState<T> {
  data: T | null
  error: Error | null
  loading: boolean
  reload: () => void
}

interface Settled<T> {
  key: string
  data: T | null
  error: Error | null
}

/** Run an abortable async function on mount / when deps change; exposes loading + error.
 *  `deps` must be JSON-serializable (symbols, numbers): they key the request. */
export function useAsync<T>(fn: (signal: AbortSignal) => Promise<T>, deps: readonly unknown[]): AsyncState<T> {
  const [tick, setTick] = useState(0)
  const [settled, setSettled] = useState<Settled<T>>({ key: '', data: null, error: null })
  const key = `${JSON.stringify(deps)}#${tick}`
  const run = useEffectEvent((signal: AbortSignal) => fn(signal))

  useEffect(() => {
    const ctrl = new AbortController()
    run(ctrl.signal)
      .then((data) => {
        if (!ctrl.signal.aborted) setSettled({ key, data, error: null })
      })
      .catch((e: unknown) => {
        if (ctrl.signal.aborted) return
        const error = e instanceof Error ? e : new Error(String(e))
        setSettled((prev) => ({ key, data: prev.data, error }))
      })
    return () => ctrl.abort()
  }, [key])

  const reload = useCallback(() => setTick((t) => t + 1), [])
  // "loading" is derived: the latest request has not settled yet
  return { data: settled.data, error: settled.key === key ? settled.error : null, loading: settled.key !== key, reload }
}
