"""Binance USD-M Futures public REST client (depth snapshot only; no API key)."""

from __future__ import annotations

import httpx

from app.exchanges.binance.models import DepthSnapshot
from app.exchanges.binance.parser import ParseError, parse_snapshot


class SnapshotError(RuntimeError):
    pass


class BinanceRestClient:
    def __init__(self, base_url: str, client: httpx.AsyncClient | None = None) -> None:
        self._owns = client is None
        self._client = client or httpx.AsyncClient(base_url=base_url, timeout=10.0)

    async def fetch_depth(self, symbol: str, limit: int = 1000) -> DepthSnapshot:
        try:
            resp = await self._client.get(
                "/fapi/v1/depth", params={"symbol": symbol.upper(), "limit": limit}
            )
        except httpx.HTTPError as exc:
            raise SnapshotError(f"snapshot request failed: {exc}") from exc
        if resp.status_code in (418, 429):
            raise SnapshotError(f"rate limited (HTTP {resp.status_code}); back off")
        if resp.status_code != 200:
            raise SnapshotError(f"unexpected HTTP {resp.status_code}: {resp.text[:200]}")
        try:
            return parse_snapshot(resp.json(), symbol.upper())
        except (ValueError, ParseError) as exc:
            raise SnapshotError(f"bad snapshot payload: {exc}") from exc

    async def aclose(self) -> None:
        if self._owns:
            await self._client.aclose()
