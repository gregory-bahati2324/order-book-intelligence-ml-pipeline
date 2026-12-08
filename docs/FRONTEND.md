# Frontend (Phase 7)

React 19 + TypeScript + Vite + Tailwind 4, Lightweight Charts 5 (price), Recharts (bar charts), Lucide icons.
Self-hosted Instrument Sans (tabular numerals). No data is fabricated in the live UI; the only synthetic source is
the clearly labelled simulator (`backend/tools/fake_exchange.py`), which makes the UI show a persistent banner.

## Run
```
scripts/dev_simulated.sh                      # simulator + API + UI, no Binance access needed
# or against the real feed:  (backend) python -m app     (frontend) npm run dev
cd frontend && npm test | npm run lint | npm run typecheck | npm run build
```

## Design decisions
* **Validity first.** The UI shows the book/analytics only while the socket is open AND the server says
  `book_valid`. A disconnect or `book_valid:false` clears them immediately (store), panels hide their content and
  state the reason (`Panel gate`), the status pill always says what is happening in words, and the heatmap's
  "now" strip reads "Feed paused" instead of showing a stale book.
* **Sonar concept.** Deep marine palette; bids sky blue, asks amber (colour-blind-safe pair; green/red in Layout).
  Direction is always also conveyed by icon or words, never colour alone.
* **Liquidity heatmap** (`components/heatmap`): time x price grid of displayed size. History from
  `/market/heatmap` (adaptive row merging on 422), live columns from the `heatmap` WebSocket channel, merged without
  double counting. Time gaps are explicit empty columns (never squeezed shut); "Changes" mode shows additions and
  withdrawals and refuses to compute a change across a gap. Fixed pixel width per column, wheel/drag/keyboard
  zoom and pan, hover readout, depth profile of the newest column. Rendering math is pure (`heatmapModel.ts`).
* **State.** `MarketStore` + `useSyncExternalStore` slices: a trades frame does not re-render the order book.
  High-rate data (mid ticks, heatmap columns) bypasses React state through event streams.
* **Socket.** Exponential backoff with jitter that resets only after the server's `hello`; heartbeat and stall
  detection (half-open sockets); close code 1008 is final (no retry loop); strict frame validation.
* **Configurable layout.** Panel visibility + presets + colour scheme persisted in localStorage.

## Verified
84 unit/integration tests (frame validation, socket reconnection, store validity rules, heatmap model, every panel,
app-level flows including disconnect, rejection, REST failure, symbol switch). Ten deliberately injected bugs in the
validity/socket/heatmap logic are all caught. Lint clean (including React Compiler hook rules), strict TypeScript.
Looked at in headless Chromium at 1600 px and 390 px against the simulated feed, including the feed-lost state.

## Not verified
Real Binance data; real GPUs/browsers other than Chromium; screen-reader behaviour beyond semantics/labels;
long-session memory growth (heatmap capped at 2400 columns, mid ticks at 7200, trades at 300).
