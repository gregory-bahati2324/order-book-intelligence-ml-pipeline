"""FastAPI adapter for the connection hub: /ws/v1/market/{symbol}."""

from __future__ import annotations

import contextlib

from fastapi import APIRouter, WebSocket

from app.api.websocket.hub import POLICY_VIOLATION, HubError

router = APIRouter()


@router.websocket("/ws/v1/market/{symbol}")
async def market_stream(websocket: WebSocket, symbol: str) -> None:
    hub = websocket.app.state.hub
    await websocket.accept()
    try:
        session = hub.register(websocket, symbol)
    except HubError as exc:
        with contextlib.suppress(Exception):
            await websocket.close(code=exc.code, reason=exc.message)
        return
    code, reason = 1000, ""
    try:
        while True:
            msg = await websocket.receive()
            if msg["type"] == "websocket.disconnect":
                break
            if msg.get("text") is None:
                raise HubError(POLICY_VIOLATION, "binary messages are not supported")
            hub.handle_message(session, msg["text"])
    except HubError as exc:
        code, reason = exc.code, exc.message
    except Exception:  # client vanished mid-receive etc.
        code, reason = 1011, "internal error"
    finally:
        await hub.unregister(session, code, reason)
