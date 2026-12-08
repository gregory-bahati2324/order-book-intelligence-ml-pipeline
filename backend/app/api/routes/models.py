"""Model registry endpoints.

The registry is a directory of ``<data>/models/<version>/metadata.json`` files written by
the training pipeline (Phase 9). Until models are trained these endpoints honestly return
empty lists; nothing here fabricates predictions or performance.
"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi import APIRouter, Request

router = APIRouter(prefix="/models", tags=["models"])


def _load(models_dir: Path) -> list[dict]:
    out: list[dict] = []
    if not models_dir.is_dir():
        return out
    for meta in sorted(models_dir.glob("*/metadata.json")):
        try:
            data = json.loads(meta.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue  # unreadable metadata is skipped, never invented
        if isinstance(data, dict):
            data.setdefault("version", meta.parent.name)
            out.append(data)
    return out


@router.get("")
def list_models(request: Request) -> dict:
    models = _load(request.app.state.settings.data_dir / "models")
    return {
        "models": models,
        "status": "ok" if models else "no_models_registered",
        "disclaimer": "Predictions are experimental research outputs, not trading signals.",
    }


@router.get("/performance")
def performance(request: Request) -> dict:
    models = _load(request.app.state.settings.data_dir / "models")
    return {
        "performance": [
            {
                "version": m["version"],
                "metrics": m.get("metrics"),
                "evaluation": m.get("evaluation"),
            }
            for m in models
            if m.get("metrics") or m.get("evaluation")
        ],
        "status": "ok" if models else "no_models_registered",
    }
