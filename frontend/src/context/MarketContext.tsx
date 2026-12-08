import { createContext, useContext, useEffect, useMemo, useRef, useSyncExternalStore, type ReactNode } from 'react'
import { MarketSocket, marketWsUrl } from '@/services/socket'
import { MarketStore, type MarketState } from '@/services/store'
import type { Channel } from '@/types/market'

const CHANNELS: Channel[] = ['book', 'analytics', 'trades', 'status', 'heatmap']

const MarketCtx = createContext<MarketStore | null>(null)

/** Owns the store + socket for one symbol. Switching symbols (via `key`) tears both down. */
export function MarketProvider({
  symbol,
  depth,
  children,
  socketFactory,
}: {
  symbol: string
  depth: number
  children: ReactNode
  /** test seam */
  socketFactory?: (opts: ConstructorParameters<typeof MarketSocket>[0]) => MarketSocket
}) {
  const store = useMemo(() => new MarketStore(symbol), [symbol])
  const socketRef = useRef<MarketSocket | null>(null)
  const depthRef = useRef(depth)
  useEffect(() => {
    depthRef.current = depth
  }, [depth])

  useEffect(() => {
    const make = socketFactory ?? ((o) => new MarketSocket(o))
    const sock = make({
      url: marketWsUrl(symbol),
      subscription: { channels: CHANNELS, depth: depthRef.current, intervalMs: 100 },
      onFrame: (f) => store.applyFrame(f),
      onConnection: (info) => store.setConnection(info),
      onInvalidFrame: () => store.noteInvalidFrame(),
    })
    socketRef.current = sock
    sock.start()
    return () => {
      sock.stop()
      socketRef.current = null
    }
  }, [symbol, store, socketFactory])

  useEffect(() => {
    socketRef.current?.setSubscription({ channels: CHANNELS, depth, intervalMs: 100 })
  }, [depth])

  return <MarketCtx.Provider value={store}>{children}</MarketCtx.Provider>
}

export function useMarketStore(): MarketStore {
  const s = useContext(MarketCtx)
  if (!s) throw new Error('useMarketStore must be used inside MarketProvider')
  return s
}

/** Subscribe to one slice of market state; re-renders only when that slice's identity changes. */
export function useMarket<T>(selector: (s: MarketState) => T): T {
  const store = useMarketStore()
  return useSyncExternalStore(store.subscribe, () => selector(store.getState()))
}

export { MarketCtx }
