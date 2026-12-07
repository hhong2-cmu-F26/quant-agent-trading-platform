"""Alpha Vantage daily bars as ``PriceBar``s, for the OHLCV router's fallback slot."""

from __future__ import annotations

from datetime import UTC, datetime
from io import StringIO

import pandas as pd

from ....core.market_data import PriceBar
from ...errors import NoMarketDataError, VendorUnavailableError
from ...symbols import normalize_symbol
from .stock import get_stock


class AlphaVantageOHLCVVendor:
    """Daily bars, point-in-time: the CSV is trimmed to ``[start, end]`` before parsing."""

    name = "alpha_vantage"

    def __init__(self, fetch=get_stock):
        self._fetch = fetch

    def fetch_bars(self, symbol: str, start: str, end: str) -> list[PriceBar]:
        canonical = normalize_symbol(symbol)
        csv = self._fetch(canonical, start, end)
        if not csv or not csv.strip():
            raise NoMarketDataError(symbol, canonical, "Alpha Vantage returned no rows")
        try:
            frame = pd.read_csv(StringIO(csv))
        except Exception as exc:  # noqa: BLE001 - an unreadable body is a vendor fault
            raise VendorUnavailableError(
                f"unreadable Alpha Vantage response: {exc}"
            ) from exc
        required = {"open", "high", "low", "close"}
        if frame.empty or not required <= set(frame.columns):
            raise NoMarketDataError(
                symbol, canonical, "Alpha Vantage returned no OHLC rows"
            )
        date_col = frame.columns[0]
        frame = frame.dropna(subset=list(required))
        bars = []
        for row in frame.itertuples(index=False):
            day = pd.to_datetime(getattr(row, date_col)).date()
            if not (start <= day.isoformat() <= end):
                continue
            split = pd.to_numeric(
                getattr(row, "split_coefficient", None), errors="coerce"
            )
            bars.append(
                PriceBar(
                    symbol=canonical,
                    timestamp=datetime(day.year, day.month, day.day, tzinfo=UTC),
                    open=float(row.open),
                    high=float(row.high),
                    low=float(row.low),
                    close=float(row.close),
                    volume=float(getattr(row, "volume", 0) or 0),
                    price_basis="as_traded",
                    split_ratio=float(split) if pd.notna(split) and split > 0 else None,
                )
            )
        if not bars:
            raise NoMarketDataError(
                symbol, canonical, f"no Alpha Vantage bars in {start}..{end}"
            )
        return sorted(bars, key=lambda b: b.timestamp)
