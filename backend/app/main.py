"""Application factory.

    uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000

Startup launches the market runtime (exchange connectivity, storage, analytics); the API
keeps serving (and reports ``degraded``) if the exchange is unreachable.
"""

from __future__ import annotations

from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes import analytics, health, labels, market, models, orderbook, strategy_lab
from app.api.websocket import market_stream
from app.api.websocket.hub import ConnectionHub
from app.config.settings import Settings, get_settings
from app.services.runtime import MarketRuntime
from app.utils.logging import configure_logging

log = structlog.get_logger()


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        configure_logging(settings.log_level)
        hub = ConnectionHub(
            settings.symbols,
            max_clients=settings.ws_max_clients,
            send_timeout_s=settings.ws_send_timeout_s,
            min_interval_ms=settings.ws_min_interval_ms,
            max_depth=settings.ws_max_depth,
            max_inbound_per_s=settings.ws_max_inbound_per_s,
            trade_buffer=settings.trade_buffer,
        )
        runtime = MarketRuntime(settings, hub)
        app.state.hub, app.state.runtime = hub, runtime
        await runtime.start()
        try:
            yield
        finally:
            await hub.close_all()
            await runtime.stop()

    app = FastAPI(
        title="Order Book Intelligence System",
        version="0.6.0",
        description="Research API. Analytics/predictions are experimental, not trading signals.",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,  # explicit list; never "*"
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type"],
    )
    for r in (health, market, orderbook, analytics, models, labels, strategy_lab):
        app.include_router(r.router, prefix="/api/v1")
    app.include_router(market_stream.router)
    return app
