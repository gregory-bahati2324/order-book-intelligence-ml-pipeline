# Render + Supabase Storage deployment

This project keeps its existing local Parquet writer and adds a background Supabase
Storage archive. The collector's WebSocket message path does not make network uploads;
the archive worker uploads only completed `.parquet` files produced by the atomic writer.

## Render service

- Runtime: Python 3.12+
- Root directory: `backend`
- Build command: `pip install -r requirements.txt`
- Start command:

  ```bash
  uvicorn app.main:create_app --factory --host 0.0.0.0 --port $PORT
  ```

## Environment variables

Set these in Render, not in Git:

| Variable | Suggested value | Purpose |
|---|---|---|
| `OBIS_SUPABASE_URL` | `https://YOUR_PROJECT_REF.supabase.co` | Supabase project URL (not the `/rest/v1/` URL) |
| `OBIS_SUPABASE_BUCKET` | `obis-market-data` | Existing private Storage bucket |
| `OBIS_SUPABASE_SECRET_KEY` | Set privately in Render | Supabase secret key; never commit it |
| `OBIS_ARCHIVE_INTERVAL_S` | `15` | How often the archive scans for completed files |
| `OBIS_ARCHIVE_MIN_AGE_S` | `10` | Minimum file age before upload |
| `OBIS_ARCHIVE_LOCAL_RETENTION_HOURS` | `1` | Keep a one-hour local cache for API history, then remove uploaded local copies |
| `OBIS_STORAGE_MIN_FREE_BYTES` | `50000000` | Stop local writes if free disk falls below about 50 MB |
| `OBIS_LOG_LEVEL` | `INFO` | Application logging |

`OBIS_SUPABASE_SECRET_KEY` must be the Supabase server-side secret/service key, never a publishable/anon key.
Do not place it in GitHub, frontend variables, source code, or screenshots.

## Object layout

Parquet objects preserve the existing relative partition structure, for example:

```text
depth/symbol=BTCUSDT/date=2026-12-08/hour=16/part-....parquet
trades/symbol=BTCUSDT/date=2026-12-08/hour=16/part-....parquet
snapshots/symbol=BTCUSDT/date=2026-12-08/hour=16/part-....parquet
```

A local upload manifest avoids uploading the same unchanged file repeatedly. The gap log
is periodically synchronized to `_meta/gaps.jsonl`. Uploads are retried on later scan cycles
if a request fails. The uploader uses deterministic object names and treats Supabase's "Asset Already Exists"
response as an already-uploaded object.

The local cache is intentionally only one hour by default. Historical API queries older
than the local cache will not be available from the running Render process; the archived
Parquet files remain in Supabase for later download and ML training.

## Capacity and validation

The Supabase Free Storage quota and Render's ephemeral disk are finite. Do not assume they
will hold one or two weeks of high-frequency depth data. First run a short controlled
collection, inspect the uploaded object sizes and the Render `/api/v1/health` response,
then calculate the observed GB/day and compare it with the remaining quota. If the data
rate exceeds the quota, reduce captured streams/sampling or arrange more storage before
starting a long collection.

The uploader currently rejects individual files larger than Supabase's default 50 MB
upload limit; such files remain local and are reported in health/logs. Keep writer flush
sizes small enough that each Parquet part stays below this limit.

## Health

The health endpoint includes an `archive` object with per-process upload counts, failures,
last success time, and the last error. An enabled archive with repeated failures must be
investigated before relying on the dataset.
