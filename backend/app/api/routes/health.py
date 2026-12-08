from fastapi import APIRouter, Depends, Response

from app.api.deps import get_runtime
from app.services.runtime import MarketRuntime

router = APIRouter(tags=["health"])


@router.get("/health")
def health(runtime: MarketRuntime = Depends(get_runtime)) -> dict:
    """Detailed status. Always 200 (liveness); inspect ``status``/``issues`` for degradation."""
    return runtime.health()


@router.get("/health/ready")
def ready(response: Response, runtime: MarketRuntime = Depends(get_runtime)) -> dict:
    """Readiness: 200 only when every tracked order book is synchronized."""
    ok = runtime.ready()
    if not ok:
        response.status_code = 503
    return {
        "ready": ok,
        "symbols": {s: sr.sync_state for s, sr in runtime.symbols.items()},
    }
