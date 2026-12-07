"""Fetch daily bars from the vendor chain into the store, then check their quality."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from ..core.market_data import DataQualityChecker, PriceBar
from ..core.store import Repository
from .errors import NoMarketDataError, VendorError
from .router import OHLCVRouter, default_ohlcv_router
from .symbols import normalize_symbol


class BarIngestionService:
    def __init__(self, store: Repository, router: OHLCVRouter | None = None):
        self.store = store
        self._router = router
        self.quality_checker = DataQualityChecker()

    @property
    def router(self) -> OHLCVRouter:
        if self._router is None:
            self._router = default_ohlcv_router()
        return self._router

    def ingest(
        self,
        symbols: list[str],
        start: str | None = None,
        end: str | None = None,
        lookback_days: int = 365,
    ) -> dict[str, Any]:
        end = end or datetime.now(UTC).strftime("%Y-%m-%d")
        start = start or (
            datetime.strptime(end, "%Y-%m-%d") - timedelta(days=lookback_days)
        ).strftime("%Y-%m-%d")
        if start > end:
            raise ValueError("start must not be after end")
        if not symbols:
            raise ValueError("at least one symbol is required")

        results = []
        for raw in symbols:
            symbol = normalize_symbol(raw)
            try:
                bars, source = self.router.fetch_bars(symbol, start, end)
                backfill = self._backfill_legacy_bars(symbol, bars)
                saved = self.store.save_price_bars([*backfill, *bars])[len(backfill) :]
            except (VendorError, ValueError) as exc:
                self.store.audit(
                    "market_data_ingest_failed",
                    symbol=symbol,
                    start=start,
                    end=end,
                    error_type=type(exc).__name__,
                    error=str(exc),
                )
                results.append(
                    {
                        "symbol": symbol,
                        "ingested": 0,
                        "error": str(exc),
                        "error_type": type(exc).__name__,
                    }
                )
                continue

            window_end = datetime.strptime(end, "%Y-%m-%d").replace(
                tzinfo=UTC
            ) + timedelta(days=1, microseconds=-1)
            report = self.quality_checker.check(
                self.store.list_price_bars(symbol, limit=len(saved), as_of=window_end),
                expected_symbol=symbol,
            )
            self.store.audit(
                "market_data_ingested",
                symbol=symbol,
                source=source,
                start=start,
                end=end,
                count=len(saved),
                latest_timestamp=saved[-1].timestamp,
                quality_passed=report.passed,
                quality_issue_count=report.issue_count,
            )
            results.append(
                {
                    "symbol": symbol,
                    "source": source,
                    "ingested": len(saved),
                    "first_timestamp": saved[0].timestamp.isoformat(),
                    "latest_timestamp": saved[-1].timestamp.isoformat(),
                    "quality": report.model_dump(mode="json"),
                }
            )

        return {
            "start": start,
            "end": end,
            "succeeded": sum(1 for r in results if "error" not in r),
            "failed": sum(1 for r in results if "error" in r),
            "results": results,
        }

    def _backfill_legacy_bars(
        self, symbol: str, bars: list[PriceBar]
    ) -> list[PriceBar]:
        """Replace the old price basis in one batch, or leave the old series intact."""
        if not bars or any(bar.price_basis != "as_traded" for bar in bars):
            return []
        refreshed = {bar.timestamp.isoformat() for bar in bars}
        legacy = {
            bar.timestamp.isoformat(): bar.timestamp.date().isoformat()
            for bar in self.store.list_price_bars(symbol, limit=None)
            if bar.price_basis != "as_traded"
            and bar.timestamp.isoformat() not in refreshed
        }
        if not legacy:
            return []

        replacement, _ = self.router.fetch_bars(
            symbol, min(legacy.values()), max(legacy.values())
        )
        backfill = {
            bar.timestamp.isoformat(): bar
            for bar in replacement
            if bar.price_basis == "as_traded" and bar.timestamp.isoformat() in legacy
        }
        if legacy.keys() != backfill.keys():
            raise NoMarketDataError(
                symbol,
                detail="cannot refresh every stored bar on the as-traded price basis",
            )
        return list(backfill.values())
