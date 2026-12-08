"""Shared request dependencies: strict symbol validation and runtime access."""

from __future__ import annotations

import re

from fastapi import HTTPException, Request

from app.services.runtime import MarketRuntime, SymbolRuntime

_SYMBOL_RE = re.compile(r"^[A-Za-z0-9]{3,20}$")


def get_runtime(request: Request) -> MarketRuntime:
    return request.app.state.runtime


def get_symbol_runtime(symbol: str, request: Request) -> SymbolRuntime:
    if not _SYMBOL_RE.fullmatch(symbol):
        raise HTTPException(status_code=422, detail="invalid symbol format")
    sr = request.app.state.runtime.get(symbol)
    if sr is None:
        raise HTTPException(status_code=404, detail=f"symbol {symbol.upper()} is not tracked")
    return sr
