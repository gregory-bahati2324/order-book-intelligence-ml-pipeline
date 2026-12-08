import time

from fastapi import APIRouter, Depends, HTTPException, Query

from app.api.deps import get_symbol_runtime
from app.api.serializers import book_payload
from app.services.runtime import SymbolRuntime

router = APIRouter(prefix="/orderbook", tags=["orderbook"])


@router.get("/{symbol}")
def get_orderbook(
    depth: int = Query(20, ge=1, le=500),
    sr: SymbolRuntime = Depends(get_symbol_runtime),
) -> dict:
    """Current synchronized book. 503 (never a stale/partial book) while unsynchronized."""
    book = sr.synced_book()
    if book is None or book.best_bid is None or book.best_ask is None:
        raise HTTPException(
            status_code=503,
            detail={"error": "order_book_not_synchronized", "state": sr.sync_state},
        )
    payload = book_payload(
        sr.symbol,
        int(time.time() * 1000),
        0,
        sr.collector.pipeline.manager.sync.last_update_id,
        book.top_bids(depth),
        book.top_asks(depth),
        depth,
    )
    payload["type"] = "orderbook"
    return payload
