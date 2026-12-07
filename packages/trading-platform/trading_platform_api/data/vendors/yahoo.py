"""Daily OHLCV bars from Yahoo Finance."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta

import pandas as pd

from ...core.market_data import PriceBar
from ..errors import NoMarketDataError, VendorUnavailableError
from ..symbols import normalize_symbol

logger = logging.getLogger(__name__)

# A latest bar this many calendar days before the requested end is stale (#1021 upstream).
MAX_OHLCV_STALE_DAYS = 10

HistoryFn = Callable[[str, str, str], pd.DataFrame | None]


def _answered_empty(exc: Exception) -> bool:
    """Whether Yahoo answered that it has nothing for the symbol (vs. a failed request)."""
    try:
        from yfinance.exceptions import YFPricesMissingError
    except ImportError:  # pragma: no cover
        return False
    if isinstance(exc, YFPricesMissingError):
        reason = exc.yahoo_reason
        return "status_code" not in (exc.debug_info or "") and (
            reason is None or reason.startswith("Data doesn't exist")
        )
    return getattr(getattr(exc, "response", None), "status_code", None) == 404


def yf_retry(func, max_retries: int = 3, base_delay: float = 2.0, sleep=time.sleep):
    """Run a yfinance call, retrying rate limits with exponential backoff.

    Returns None when Yahoo answers that it has no data; raises
    ``VendorUnavailableError`` for anything that failed in transit.
    """
    from yfinance.exceptions import YFRateLimitError

    for attempt in range(max_retries + 1):
        try:
            return func()
        except YFRateLimitError as exc:
            if attempt < max_retries:
                delay = base_delay * (2**attempt)
                logger.warning(
                    "Yahoo rate limited, retrying in %.0fs (%d/%d)",
                    delay,
                    attempt + 1,
                    max_retries,
                )
                sleep(delay)
            else:
                raise VendorUnavailableError(
                    f"Yahoo rate limited after {max_retries} retries"
                ) from exc
        except Exception as exc:
            if _answered_empty(exc):
                return None
            raise VendorUnavailableError(
                f"Yahoo request failed: {type(exc).__name__}"
            ) from exc
    return None


def _default_history(
    canonical: str, start: str, end_exclusive: str
) -> pd.DataFrame | None:
    import yfinance as yf

    yf.config.debug.hide_exceptions = False
    # In a single response, get prices and all splits after them. Yahoo's native
    # OHLC is already split-normalized, even with dividend adjustment disabled.
    through = max(
        end_exclusive, (datetime.now(UTC).date() + timedelta(days=1)).isoformat()
    )
    frame = yf_retry(
        lambda: yf.Ticker(canonical).history(
            start=start,
            end=through,
            auto_adjust=False,
            actions=True,
        )
    )
    if frame is None or frame.empty:
        return frame
    frame = frame.sort_index()
    splits = frame["Stock Splits"].fillna(0).replace(0, 1)
    # The split day's own bar is already on the new share basis.
    factor = splits.iloc[::-1].cumprod().iloc[::-1].shift(-1, fill_value=1)
    columns = ["Open", "High", "Low", "Close"]
    frame[columns] = frame[columns].mul(factor, axis=0)
    frame["Volume"] = frame["Volume"].div(factor)
    return frame


def _bar_date(value) -> date | None:
    """A bar's own local trading date (tz dropped, not converted), or None."""
    if pd.isna(value):
        return None
    ts = pd.Timestamp(value)
    if ts.tzinfo is not None:
        ts = ts.tz_localize(None)
    return ts.date()


class YahooOHLCVVendor:
    """Daily bars, point-in-time: never returns a bar dated after ``end``."""

    name = "yahoo"

    def __init__(
        self,
        history_fn: HistoryFn | None = None,
        max_stale_days: int = MAX_OHLCV_STALE_DAYS,
    ):
        self._history = history_fn or _default_history
        self.max_stale_days = max_stale_days

    def fetch_bars(self, symbol: str, start: str, end: str) -> list[PriceBar]:
        canonical = normalize_symbol(symbol)
        # yfinance ``end`` is exclusive; ask for the day after so ``end`` itself is included.
        end_exclusive = (
            datetime.strptime(end, "%Y-%m-%d") + timedelta(days=1)
        ).strftime("%Y-%m-%d")
        frame = self._history(canonical, start, end_exclusive)
        if frame is None or frame.empty or "Close" not in frame.columns:
            raise NoMarketDataError(symbol, canonical, "no price rows")

        frame = frame.reset_index()
        date_col = next(
            (c for c in ("Date", "Datetime", "date", "index") if c in frame.columns),
            None,
        )
        if date_col is None:
            raise NoMarketDataError(symbol, canonical, "price rows carry no dates")

        start_date, end_date = date.fromisoformat(start), date.fromisoformat(end)
        bars: list[PriceBar] = []
        for row in frame.to_dict("records"):
            bar_day = _bar_date(row[date_col])
            if bar_day is None or not start_date <= bar_day <= end_date:
                continue
            values = {
                k: pd.to_numeric(row.get(k.capitalize()), errors="coerce")
                for k in ("open", "high", "low", "close")
            }
            if any(pd.isna(v) for v in values.values()):
                continue  # unsettled or unreported session
            volume = pd.to_numeric(row.get("Volume"), errors="coerce")
            split = pd.to_numeric(row.get("Stock Splits"), errors="coerce")
            bars.append(
                PriceBar(
                    symbol=symbol.strip().upper(),
                    timestamp=datetime(
                        bar_day.year, bar_day.month, bar_day.day, tzinfo=UTC
                    ),
                    volume=0.0 if pd.isna(volume) else float(volume),
                    price_basis="as_traded",
                    split_ratio=float(split)
                    if not pd.isna(split) and split > 0
                    else 1.0,
                    **{k: float(v) for k, v in values.items()},
                )
            )

        if not bars:
            raise NoMarketDataError(
                symbol, canonical, "no bar in range has a full OHLC"
            )
        bars.sort(key=lambda bar: bar.timestamp)
        stale_days = (end_date - bars[-1].timestamp.date()).days
        if stale_days > self.max_stale_days:
            raise NoMarketDataError(
                symbol,
                canonical,
                f"latest bar is {bars[-1].timestamp.date()}, {stale_days} days before {end_date} (stale)",
            )
        return bars
