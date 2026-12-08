import '@testing-library/jest-dom/vitest'
import { cleanup } from '@testing-library/react'
import { afterEach } from 'vitest'

// jsdom lacks these; Recharts/ResizeObserver users need a stub.
class RO {
  observe() {}
  unobserve() {}
  disconnect() {}
}
;(globalThis as unknown as { ResizeObserver: typeof RO }).ResizeObserver = RO
if (!window.matchMedia) {
  window.matchMedia = ((q: string) => ({ matches: false, media: q, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {}, onchange: null, dispatchEvent: () => false })) as typeof window.matchMedia
}

afterEach(() => {
  cleanup()
  localStorage.clear()
})

// jsdom has no canvas: give components a harmless 2D context and ImageData.
if (!('ImageData' in globalThis)) {
  ;(globalThis as unknown as { ImageData: unknown }).ImageData = class {
    constructor(public data: Uint8ClampedArray, public width: number, public height: number) {}
  }
}
HTMLCanvasElement.prototype.getContext = (() =>
  new Proxy({ canvas: null } as Record<string, unknown>, {
    get: (t, k) => (k in t ? t[k as string] : () => undefined),
    set: () => true,
  })) as unknown as typeof HTMLCanvasElement.prototype.getContext
