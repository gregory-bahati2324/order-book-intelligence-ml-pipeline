# Label explorer

A read-only view of stored movement labels. It never computes or changes a label.
Rules behind the labels: [LABEL_GENERATION.md](LABEL_GENERATION.md).

## Run it (PowerShell)

Try it first on synthetic data (use a new, empty folder):

```powershell
cd C:\order-book-intelligence\backend
python -m app.ml demo-data --data-dir .\demo-data
python -m app.ml serve --data-dir .\demo-data
```

In a second window:

```powershell
cd C:\order-book-intelligence\frontend
npm install
npm run dev
```

Open <http://localhost:5173/#labels>.

For your own captured data, run `replay` and `labels` first (DATA_PIPELINE.md), then
`python -m app.ml serve --data-dir .\data`. `serve` listens on port 8000, opens no exchange
connection and captures nothing. If the full backend (`python -m app`) is already running,
do not start `serve`: it exposes the same label endpoints.

## What is on screen

| Panel | Shows |
|---|---|
| How a decision gets its label | The rule, filled in with the settings of the selected label set |
| Label counts by horizon | DOWN / NEUTRAL / UP shares, and decisions left unlabelled, by reason |
| Labels over time | Mid price, with the number of decisions per label under it. Click to open one |
| One decision | Price before and after T, both barriers, the horizon, the first touch, the arithmetic, all horizons, and a few inputs known at T |

"Find" jumps between episodes (runs of consecutive decisions with the same label).

The price line in "Labels over time" carries one marker at the first decision of each UP episode
(blue, `#3a9be8`) and each DOWN episode (amber, `#c98418`), at that decision's timestamp and stored
mid. They come from `timeline()["impulses"]`, are read from stored labels, and follow the selected
horizon.

## Reading it correctly

- A label says which barrier the **mid-price** touched first. It is not a trade result:
  fees, spread, latency and queue position are not applied. With the default settings the
  trading-cost floor is off, and the view says when a barrier is smaller than fee plus spread.
- Neighbouring decisions share almost the same future; counts are not independent samples.
- The shaded 10 s input window is the dataset default (100 steps of 100 ms). A dataset built
  with another sequence length uses a different window; labels are unaffected.
- The timeline price is thinned for long windows (first, low, high and last of each slice
  are kept). The decision chart is not thinned.
- Demo data is a random simulation, marked on screen. Do not train or draw conclusions on it.

## Endpoints

Under `/api/v1/labels`: `sets`, `{run}/{labels}/timeline`, `.../find`, `.../detail`.
Implementation: `app/ml/label_view.py`, `app/api/routes/labels.py`, `app/ml/viewer.py`.

## Impulse onset (v2) view

The Labels page has a method switch. **Impulse onset (v2)** shows, per movement, its start (dot in the exact UP /
DOWN bar colour), the end of the sharp move (ring), where it was confirmed (diamond), the peak (square) and the followed movement (thick line; thicker =
strong) on the price line, with a lane of movement extents and the stored decisions below. "One movement" shows
the price before and after, the levels that defined it (origin, onset, sharp, significant, strong), the last input
time T and what comes after it, the decisions taken before it and some inputs known then. "Compare parameter
sets" edits every parameter, detects movements for the stored set (A) and the edited set (B) on the window shown,
draws B as a second lane, tabulates the differences and prints the `--set` arguments to store B. Nothing is
stored by the comparison. Endpoints are listed in `docs/API.md`.
