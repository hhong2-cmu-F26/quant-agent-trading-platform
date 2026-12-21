"""Market data routes: stored bars, ingestion, quality checks and features."""

from __future__ import annotations

import asyncio
from datetime import datetime

from fastapi import APIRouter
from pydantic import BaseModel

from ..core.market_data import PriceBar
from . import wiring
from .errors import bad_request

router = APIRouter()


class FeatureRequest(BaseModel):
    bars: list[PriceBar]
    lookback: int = 20


class StoredFeatureRequest(BaseModel):
    symbol: str
    lookback: int = 20
    limit: int = 200


class StoredQualityRequest(BaseModel):
    symbol: str
    limit: int = 200
    max_staleness_seconds: int | None = None


class PriceBarsRequest(BaseModel):
    bars: list[PriceBar]


class IngestBarsRequest(BaseModel):
    symbols: list[str]
    start: str | None = None
    end: str | None = None
    lookback_days: int = 365


@router.post("/market-data/bars")
async def save_price_bars(request: PriceBarsRequest):
    try:
        bars = wiring.repository.save_price_bars(request.bars)
    except ValueError as exc:
        raise bad_request(exc) from exc
    if bars:
        wiring.repository.audit(
            "market_data_bars_saved",
            symbol=bars[-1].symbol,
            count=len(bars),
            latest_timestamp=bars[-1].timestamp,
        )
    return {"bars": bars, "count": len(bars)}


@router.post("/market-data/ingest")
async def ingest_price_bars(request: IngestBarsRequest):
    try:
        return await asyncio.to_thread(
            wiring.bar_ingestion.ingest,
            request.symbols,
            request.start,
            request.end,
            request.lookback_days,
        )
    except ValueError as exc:
        raise bad_request(exc) from exc


@router.get("/market-data/bars/{symbol}")
async def list_price_bars(symbol: str, limit: int = 200, as_of: datetime | None = None):
    return {"bars": wiring.repository.list_price_bars(symbol, limit=limit, as_of=as_of)}


@router.get("/market-data/availability/{symbol}")
async def availability(symbol: str, kind: str = "bars", as_of: datetime | None = None):
    from ..data.availability import bar_fields, document_fields
    from ..core.store import PublishedWindow

    store = wiring.repository
    if kind == "bars":
        bars = store.list_price_bars(symbol, limit=None, as_of=as_of)
        return {"count": len(bars), "fields": bar_fields(bars)}
    docs = store.list_research_documents(
        symbol, kind, PublishedWindow(as_of=as_of), limit=200
    )
    return {
        "documents": [
            {
                "id": d.id,
                "published_at": d.published_at,
                "fetched_at": d.fetched_at,
                "fields": document_fields(d),
            }
            for d in docs
        ]
    }


@router.post("/market-data/quality")
async def check_market_data_quality(request: StoredQualityRequest):
    bars = wiring.repository.list_price_bars(request.symbol, limit=request.limit)
    max_staleness = None
    if request.max_staleness_seconds is not None:
        from datetime import timedelta

        max_staleness = timedelta(seconds=request.max_staleness_seconds)
    return wiring.quality_checker.check(
        bars,
        expected_symbol=request.symbol,
        max_staleness=max_staleness,
    )


@router.post("/quant/features")
async def build_features(request: FeatureRequest):
    try:
        return wiring.feature_engine.build_snapshot(
            request.bars, lookback=request.lookback
        )
    except ValueError as exc:
        raise bad_request(exc) from exc


@router.post("/quant/features/from-store")
async def build_stored_features(request: StoredFeatureRequest):
    bars = wiring.repository.list_price_bars(request.symbol, limit=request.limit)
    try:
        return wiring.feature_engine.build_snapshot(bars, lookback=request.lookback)
    except ValueError as exc:
        raise bad_request(exc) from exc
