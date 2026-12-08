"""Strict parsing of Binance messages. Unknown extra fields are ignored; missing or
malformed required fields raise ParseError (never silently produce a partial event)."""

from __future__ import annotations

from typing import Any

import orjson

from app.exchanges.binance.models import AggTrade, DepthEvent, DepthSnapshot, PriceLevel


class ParseError(ValueError):
    pass


def _levels(raw: Any, field: str) -> tuple[PriceLevel, ...]:
    if not isinstance(raw, list):
        raise ParseError(f"{field} must be a list")
    out: list[PriceLevel] = []
    try:
        for item in raw:
            price, qty = float(item[0]), float(item[1])
            if price <= 0 or qty < 0:
                raise ParseError(f"invalid level in {field}: {item!r}")
            out.append((price, qty))
    except (TypeError, ValueError, IndexError) as exc:
        raise ParseError(f"malformed level in {field}: {exc}") from exc
    return tuple(out)


def _req(d: dict[str, Any], key: str) -> Any:
    try:
        return d[key]
    except KeyError as exc:
        raise ParseError(f"missing field {key!r}") from exc


def parse_depth_event(d: dict[str, Any], recv_time_ns: int = 0) -> DepthEvent:
    if _req(d, "e") != "depthUpdate":
        raise ParseError(f"unexpected event type {d.get('e')!r}")
    try:
        ev = DepthEvent(
            symbol=str(_req(d, "s")),
            event_time_ms=int(_req(d, "E")),
            transaction_time_ms=int(d.get("T", _req(d, "E"))),
            first_update_id=int(_req(d, "U")),
            final_update_id=int(_req(d, "u")),
            prev_final_update_id=int(_req(d, "pu")),
            bids=_levels(_req(d, "b"), "b"),
            asks=_levels(_req(d, "a"), "a"),
            recv_time_ns=recv_time_ns,
        )
    except (TypeError, ValueError) as exc:
        raise ParseError(f"malformed depth event: {exc}") from exc
    if ev.final_update_id < ev.first_update_id:
        raise ParseError("u < U in depth event")
    return ev


def parse_agg_trade(d: dict[str, Any], recv_time_ns: int = 0) -> AggTrade:
    if _req(d, "e") != "aggTrade":
        raise ParseError(f"unexpected event type {d.get('e')!r}")
    try:
        t = AggTrade(
            symbol=str(_req(d, "s")),
            trade_id=int(_req(d, "a")),
            price=float(_req(d, "p")),
            quantity=float(_req(d, "q")),
            trade_time_ms=int(_req(d, "T")),
            event_time_ms=int(_req(d, "E")),
            buyer_is_maker=bool(_req(d, "m")),
            recv_time_ns=recv_time_ns,
        )
    except (TypeError, ValueError) as exc:
        raise ParseError(f"malformed aggTrade: {exc}") from exc
    if t.price <= 0 or t.quantity <= 0:
        raise ParseError("non-positive price or quantity in aggTrade")
    return t


def parse_snapshot(d: dict[str, Any], symbol: str) -> DepthSnapshot:
    try:
        return DepthSnapshot(
            symbol=symbol,
            last_update_id=int(_req(d, "lastUpdateId")),
            event_time_ms=int(d.get("E", 0)),
            transaction_time_ms=int(d.get("T", 0)),
            bids=_levels(_req(d, "bids"), "bids"),
            asks=_levels(_req(d, "asks"), "asks"),
        )
    except (TypeError, ValueError) as exc:
        raise ParseError(f"malformed snapshot: {exc}") from exc


def parse_stream_message(raw: bytes | str, recv_time_ns: int = 0) -> DepthEvent | AggTrade | None:
    """Parse a combined-stream frame ({"stream":..., "data":...}) or a bare event.
    Returns None for frames that are valid JSON but not events we consume."""
    try:
        msg = orjson.loads(raw)
    except orjson.JSONDecodeError as exc:
        raise ParseError(f"invalid JSON: {exc}") from exc
    if not isinstance(msg, dict):
        raise ParseError("message is not an object")
    data = msg.get("data", msg)
    if not isinstance(data, dict):
        raise ParseError("data is not an object")
    kind = data.get("e")
    if kind == "depthUpdate":
        return parse_depth_event(data, recv_time_ns)
    if kind == "aggTrade":
        return parse_agg_trade(data, recv_time_ns)
    return None
