import { render } from '@testing-library/react'
import type { ReactElement } from 'react'
import { MarketCtx } from '@/context/MarketContext'
import { SettingsProvider } from '@/context/SettingsContext'
import type { ConnectionInfo } from '@/services/socket'
import { MarketStore } from '@/services/store'
import { analyticsFrame, bookFrame, statusFrame } from '@/test/fakes'

export const OPEN: ConnectionInfo = { state: 'open', attempt: 0, nextRetryAt: null, lastCloseCode: null, lastError: null, reconnects: 0 }

/** A store already holding a valid, synchronized book + analytics. */
export function liveStore(): MarketStore {
  const s = new MarketStore('BTCUSDT')
  s.setConnection(OPEN)
  s.applyFrame(statusFrame(true))
  s.applyFrame(bookFrame())
  s.applyFrame(analyticsFrame())
  return s
}

export function renderWithStore(ui: ReactElement, store: MarketStore) {
  return render(
    <SettingsProvider>
      <MarketCtx.Provider value={store}>{ui}</MarketCtx.Provider>
    </SettingsProvider>,
  )
}
