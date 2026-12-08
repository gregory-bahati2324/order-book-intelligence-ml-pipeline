"""Background archive of completed Parquet files to Supabase Storage.

The collector continues writing to the local Parquet store. This worker only sees
atomically completed files, uploads them using deterministic object paths, and keeps
a rolling local cache for the API's historical endpoints.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from urllib.parse import quote

import httpx
import structlog

log = structlog.get_logger()


class SupabaseParquetArchive:
    def __init__(
        self,
        root: Path,
        project_url: str,
        bucket: str,
        secret_key: str,
        *,
        interval_s: float = 15.0,
        min_age_s: float = 10.0,
        local_retention_hours: float = 26.0,
        timeout_s: float = 60.0,
    ) -> None:
        self.root = Path(root)
        self.project_url = project_url.rstrip("/")
        self.bucket = bucket
        self.secret_key = secret_key
        self.interval_s = max(5.0, interval_s)
        self.min_age_s = max(2.0, min_age_s)
        self.local_retention_s = max(1.0, local_retention_hours) * 3600
        self.timeout_s = timeout_s
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._client: httpx.AsyncClient | None = None
        self._manifest_path = self.root / "_meta" / "supabase_uploaded.json"
        self._manifest: dict[str, dict] = {}
        self.uploaded_files = 0
        self.uploaded_bytes = 0
        self.upload_failures = 0
        self.last_success_at: float | None = None
        self.last_error: str | None = None

    async def start(self) -> None:
        if self._task is not None:
            return
        self.root.mkdir(parents=True, exist_ok=True)
        self._manifest_path.parent.mkdir(parents=True, exist_ok=True)
        self._manifest = await asyncio.to_thread(self._load_manifest)
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(self.timeout_s),
            # New sb_secret_* API keys are API keys, not JWTs: send them via
            # `apikey`, not `Authorization: Bearer` (which expects a JWT).
            headers={"apikey": self.secret_key},
        )
        self._stop.clear()
        self._task = asyncio.create_task(self._run(), name="supabase-parquet-archive")
        log.info("supabase_archive_started", bucket=self.bucket, root=str(self.root))

    async def stop(self) -> None:
        if self._task is None:
            return
        self._stop.set()
        await self._task
        self._task = None
        if self._client is not None:
            await self._client.aclose()
            self._client = None
        log.info(
            "supabase_archive_stopped",
            uploaded_files=self.uploaded_files,
            uploaded_bytes=self.uploaded_bytes,
            upload_failures=self.upload_failures,
        )

    def stats(self) -> dict:
        return {
            "enabled": True,
            "uploaded_files_this_process": self.uploaded_files,
            "uploaded_bytes_this_process": self.uploaded_bytes,
            "upload_failures": self.upload_failures,
            "last_success_at": self.last_success_at,
            "last_error": self.last_error,
            "local_retention_hours": self.local_retention_s / 3600,
        }

    async def _run(self) -> None:
        try:
            while not self._stop.is_set():
                await self._sync_once()
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=self.interval_s)
                except TimeoutError:
                    pass
        finally:
            # StorageManager is stopped before this worker during application shutdown,
            # so this final pass also sees the final Parquet flush.
            await self._sync_once()

    async def _sync_once(self) -> None:
        now = time.time()
        try:
            files = await asyncio.to_thread(
                lambda: sorted(self.root.rglob("*.parquet"), key=lambda p: str(p))
            )
            for path in files:
                if "_quarantine" in path.parts:
                    continue
                try:
                    stat = await asyncio.to_thread(path.stat)
                    if now - stat.st_mtime < self.min_age_s:
                        continue
                    rel = path.relative_to(self.root).as_posix()
                    marker = self._manifest.get(rel)
                    if (
                        marker
                        and marker.get("size") == stat.st_size
                        and marker.get("mtime_ns") == stat.st_mtime_ns
                    ):
                        await self._delete_if_expired(path, rel, stat, now)
                        continue
                    await self._upload_file(path, rel, stat.st_size)
                    self._manifest[rel] = {
                        "size": stat.st_size,
                        "mtime_ns": stat.st_mtime_ns,
                        "uploaded_at": now,
                    }
                    await asyncio.to_thread(self._save_manifest)
                    self.uploaded_files += 1
                    self.uploaded_bytes += stat.st_size
                    self.last_success_at = now
                    self.last_error = None
                    await self._delete_if_expired(path, rel, stat, now)
                except FileNotFoundError:
                    continue
                except Exception as exc:
                    self.upload_failures += 1
                    self.last_error = f"{type(exc).__name__}: {exc}"
                    log.warning(
                        "supabase_archive_file_failed", path=str(path), error=self.last_error
                    )

            # The gap log is append-only locally. Re-upload its stable snapshot with
            # upsert enabled so the remote copy includes newly recorded data-loss windows.
            await self._sync_gap_log(now)
        except Exception as exc:
            self.upload_failures += 1
            self.last_error = f"{type(exc).__name__}: {exc}"
            log.exception("supabase_archive_scan_failed")

    async def _upload_file(self, path: Path, object_key: str, size: int) -> None:
        if self._client is None:
            raise RuntimeError("Supabase archive client is not started")
        if size > 50 * 1024 * 1024:
            raise ValueError(f"file exceeds Supabase's default 50 MB upload limit: {size} bytes")
        payload = await asyncio.to_thread(path.read_bytes)
        if len(payload) != size:
            raise RuntimeError("file changed while being read; will retry next cycle")
        url = self._object_url(object_key)
        response = await self._client.post(
            url,
            content=payload,
            headers={"Content-Type": "application/octet-stream", "x-upsert": "false"},
        )
        # Supabase standard uploads report an existing object as HTTP 400
        # ("Asset Already Exists"); some gateways may return 409.
        if response.status_code in (400, 409) and "already exists" in response.text.lower():
            return
        response.raise_for_status()

    async def _sync_gap_log(self, now: float) -> None:
        path = self.root / "_meta" / "gaps.jsonl"
        if not path.exists() or now - path.stat().st_mtime < 30:
            return
        stat = await asyncio.to_thread(path.stat)
        rel = "_meta/gaps.jsonl"
        marker = self._manifest.get(rel)
        if (
            marker
            and marker.get("size") == stat.st_size
            and marker.get("mtime_ns") == stat.st_mtime_ns
        ):
            return
        payload = await asyncio.to_thread(path.read_bytes)
        after = await asyncio.to_thread(path.stat)
        if (after.st_size, after.st_mtime_ns) != (stat.st_size, stat.st_mtime_ns):
            return  # append happened during read; retry next cycle
        if self._client is None:
            return
        response = await self._client.post(
            self._object_url(rel),
            content=payload,
            headers={"Content-Type": "application/x-ndjson", "x-upsert": "true"},
        )
        response.raise_for_status()
        self._manifest[rel] = {
            "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "uploaded_at": now,
        }
        await asyncio.to_thread(self._save_manifest)
        self.last_success_at = now
        self.last_error = None

    async def _delete_if_expired(self, path: Path, rel: str, stat, now: float) -> None:
        if now - stat.st_mtime < self.local_retention_s:
            return
        # Only remove a local copy after the remote object is confirmed in the manifest.
        marker = self._manifest.get(rel)
        if (
            not marker
            or marker.get("size") != stat.st_size
            or marker.get("mtime_ns") != stat.st_mtime_ns
        ):
            return
        await asyncio.to_thread(path.unlink, missing_ok=True)
        self._manifest.pop(rel, None)
        await asyncio.to_thread(self._save_manifest)

    def _object_url(self, object_key: str) -> str:
        bucket = quote(self.bucket, safe="")
        key = quote(object_key, safe="/")
        return f"{self.project_url}/storage/v1/object/{bucket}/{key}"

    def _load_manifest(self) -> dict[str, dict]:
        try:
            data = json.loads(self._manifest_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError):
            log.warning("supabase_archive_manifest_unreadable", path=str(self._manifest_path))
            return {}

    def _save_manifest(self) -> None:
        self._manifest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._manifest_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self._manifest, separators=(",", ":")), encoding="utf-8")
        tmp.replace(self._manifest_path)
