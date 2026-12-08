"""Read-only movement-label endpoints for the label explorer (offline research data)."""

from __future__ import annotations

import json
from collections.abc import Callable

from fastapi import APIRouter, HTTPException, Query, Request

from app.ml import label_view as view

router = APIRouter(prefix="/labels", tags=["labels"])


def _call(fn: Callable, *args) -> dict:
    try:
        return fn(*args)
    except view.NotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except view.BadRequest as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# plain ``def`` endpoints: FastAPI runs them in a worker thread, away from live ingestion
@router.get("/sets")
def sets(request: Request) -> dict:
    return _call(view.list_label_sets, request.app.state.settings.data_dir)


@router.get("/{run_id}/{label_id}/timeline")
def timeline(
    request: Request, run_id: str, label_id: str, horizon_ms: int, start_ms: int,
    window_ms: int = Query(120_000), buckets: int = Query(300),
) -> dict:
    return _call(view.timeline, request.app.state.settings.data_dir, run_id, label_id,
                 horizon_ms, start_ms, window_ms, buckets)


@router.get("/{run_id}/{label_id}/find")
def find(
    request: Request, run_id: str, label_id: str, horizon_ms: int, kind: str, ts_ms: int,
    direction: str = "next",
) -> dict:
    return _call(view.find, request.app.state.settings.data_dir, run_id, label_id,
                 horizon_ms, kind, ts_ms, direction)


@router.get("/{run_id}/{label_id}/detail")
def detail(
    request: Request, run_id: str, label_id: str, horizon_ms: int, ts_ms: int,
    context_ms: int = Query(20_000),
) -> dict:
    return _call(view.detail, request.app.state.settings.data_dir, run_id, label_id,
                 horizon_ms, ts_ms, context_ms)


# ------------------------------------------------------- impulse onset labels (method v2)
# "/impulse/..." has four path segments, so it cannot clash with the legacy three-segment routes.
@router.get("/impulse/{run_id}/{label_id}/timeline")
def impulse_timeline(
    request: Request, run_id: str, label_id: str, start_ms: int,
    window_ms: int = Query(120_000), buckets: int = Query(300),
) -> dict:
    return _call(view.impulse_timeline, request.app.state.settings.data_dir, run_id, label_id,
                 start_ms, window_ms, buckets)


@router.get("/impulse/{run_id}/{label_id}/find")
def impulse_find(
    request: Request, run_id: str, label_id: str, kind: str, ts_ms: int,
    direction: str = Query("next"),
) -> dict:
    return _call(view.impulse_find, request.app.state.settings.data_dir, run_id, label_id,
                 kind, direction, ts_ms)


@router.get("/impulse/{run_id}/{label_id}/event")
def impulse_event(
    request: Request, run_id: str, label_id: str, ts_ms: int,
    context_ms: int = Query(20_000),
) -> dict:
    return _call(view.impulse_event, request.app.state.settings.data_dir, run_id, label_id,
                 ts_ms, context_ms)


@router.get("/impulse/{run_id}/preview")
def impulse_preview(
    request: Request, run_id: str, start_ms: int, window_ms: int = Query(300_000),
    overrides: str = Query("{}", description="JSON object of impulse_onset parameters"),
) -> dict:
    try:
        parsed = json.loads(overrides)
        if not isinstance(parsed, dict):
            raise ValueError
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="overrides must be a JSON object") from exc
    return _call(view.impulse_preview, request.app.state.settings.data_dir, run_id, start_ms,
                 window_ms, parsed)
