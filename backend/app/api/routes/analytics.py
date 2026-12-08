from fastapi import APIRouter, Depends, HTTPException

from app.api.deps import get_symbol_runtime
from app.services.runtime import SymbolRuntime

router = APIRouter(prefix="/analytics", tags=["analytics"])


@router.get("/{symbol}")
def get_analytics(sr: SymbolRuntime = Depends(get_symbol_runtime)) -> dict:
    """Latest analytics computed from the synchronized book (503 until available)."""
    a = sr.analytics
    if a.latest_analytics is None:
        raise HTTPException(
            status_code=503,
            detail={"error": "analytics_unavailable", "state": sr.sync_state},
        )
    return {**a.latest_analytics, "age_ms": a.latest_snapshot_age_ms()}
