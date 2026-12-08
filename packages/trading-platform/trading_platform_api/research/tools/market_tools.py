"""Market data tools for the Market Analyst, served point-in-time from the store."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Annotated

import pandas as pd
from langchain_core.tools import tool
from langgraph.prebuilt import InjectedState

from ...data.date_window import as_of, serve_window
from ...data.errors import VendorError
from ...data.ingestion import BarIngestionService
from ...core.store import Repository

logger = logging.getLogger(__name__)

INDICATOR_DESCRIPTIONS = {
    "close_50_sma": "50 SMA: medium-term trend; dynamic support/resistance.",
    "close_200_sma": "200 SMA: long-term trend benchmark; golden/death crosses.",
    "close_10_ema": "10 EMA: responsive short-term average.",
    "macd": "MACD: momentum via the difference of EMAs.",
    "macds": "MACD signal: EMA smoothing of the MACD line.",
    "macdh": "MACD histogram: gap between MACD and its signal.",
    "rsi": "RSI: overbought/oversold momentum (70/30).",
    "boll": "Bollinger middle band (20 SMA).",
    "boll_ub": "Bollinger upper band (+2 std).",
    "boll_lb": "Bollinger lower band (-2 std).",
    "atr": "ATR: average true range, for volatility-based stops and sizing.",
    "vwma": "VWMA: volume-weighted moving average.",
}
SNAPSHOT_INDICATORS = (
    "close_10_ema",
    "close_50_sma",
    "close_200_sma",
    "rsi",
    "macd",
    "macds",
    "boll",
    "boll_ub",
    "boll_lb",
    "atr",
)
# Indicators need history before the window they are reported for (200 SMA).
WARMUP_DAYS = 400


def _day_end(day: str) -> datetime:
    return datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=UTC) + timedelta(
        days=1, microseconds=-1
    )


def _fmt(value) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return "N/A"
    if isinstance(value, float):
        return f"{value:.2f}"
    return str(value)


class MarketDataToolkit:
    def __init__(
        self,
        store: Repository,
        ingestion: BarIngestionService | None = None,
        auto_fetch: bool = True,
    ):
        self.store = store
        self.ingestion = ingestion
        self.auto_fetch = auto_fetch and ingestion is not None

    # -- data -----------------------------------------------------------------

    def frame(self, symbol: str, start: str, end: str) -> pd.DataFrame:
        """Daily research bars adjusted for known splits through ``end``."""
        rows = []
        split_factor = 1.0
        for bar in reversed(self._bars(symbol, start, end)):
            day = bar.timestamp.date().isoformat()
            if day < start:
                break
            rows.append(
                {
                    "Date": day,
                    "Open": bar.open / split_factor,
                    "High": bar.high / split_factor,
                    "Low": bar.low / split_factor,
                    "Close": bar.close / split_factor,
                    "Volume": bar.volume * split_factor,
                }
            )
            if bar.price_basis == "as_traded" and bar.split_ratio is not None:
                split_factor *= bar.split_ratio
        return pd.DataFrame(
            reversed(rows), columns=["Date", "Open", "High", "Low", "Close", "Volume"]
        )

    def _bars(self, symbol: str, start: str, end: str):
        bars = self.store.list_price_bars(symbol, limit=5_000, as_of=_day_end(end))
        if self.auto_fetch and self._needs_fetch(bars, start, end):
            try:
                self.ingestion.ingest([symbol], start=start, end=end)
            except (VendorError, ValueError) as exc:
                logger.warning("auto-fetch of %s failed: %s", symbol, exc)
            bars = self.store.list_price_bars(symbol, limit=5_000, as_of=_day_end(end))
        return bars

    @staticmethod
    def _needs_fetch(bars, start: str, end: str) -> bool:
        if not bars:
            return True
        first, last = bars[0].timestamp.date(), bars[-1].timestamp.date()
        start_d, end_d = (datetime.strptime(d, "%Y-%m-%d").date() for d in (start, end))
        return first > start_d + timedelta(days=5) or last < end_d - timedelta(days=4)

    # -- tool bodies ------------------------------------------------------------

    def stock_data(self, symbol: str, start_date: str, end_date: str) -> str:
        df = self.frame(symbol, start_date, end_date)
        if df.empty:
            return f"<no stored price data for {symbol} between {start_date} and {end_date}: unavailable, not flat>"
        header = (
            f"# Daily OHLCV for {symbol.upper()} from {start_date} to {end_date}\n"
            f"# Rows: {len(df)}; adjusted for known splits through {end_date}\n\n"
        )
        return header + df.to_csv(index=False)

    def indicators(
        self, symbol: str, indicator: str, curr_date: str, look_back_days: int = 30
    ) -> str:
        from stockstats import wrap

        names = [i.strip().lower() for i in indicator.split(",") if i.strip()]
        unknown = [n for n in names if n not in INDICATOR_DESCRIPTIONS]
        if unknown or not names:
            return (
                f"Unsupported indicator(s) {unknown or indicator!r}. "
                f"Choose from: {', '.join(INDICATOR_DESCRIPTIONS)}"
            )
        warm_start = (
            datetime.strptime(curr_date, "%Y-%m-%d") - timedelta(days=WARMUP_DAYS)
        ).strftime("%Y-%m-%d")
        df = self.frame(symbol, warm_start, curr_date)
        if df.empty:
            return f"<no stored price data for {symbol} up to {curr_date}: indicators unavailable>"
        stats = wrap(df.copy())
        window_start = (
            datetime.strptime(curr_date, "%Y-%m-%d") - timedelta(days=look_back_days)
        ).strftime("%Y-%m-%d")
        sections = []
        for name in names:
            values = stats[name]
            lines = [f"## {name} values from {window_start} to {curr_date}:", ""]
            for date, value in zip(df["Date"], values):
                if date >= window_start:
                    lines.append(f"{date}: {_fmt(float(value))}")
            lines += ["", INDICATOR_DESCRIPTIONS[name]]
            sections.append("\n".join(lines))
        return "\n\n".join(sections)

    def snapshot(self, symbol: str, curr_date: str, look_back_days: int = 30) -> str:
        from stockstats import wrap

        warm_start = (
            datetime.strptime(curr_date, "%Y-%m-%d") - timedelta(days=WARMUP_DAYS)
        ).strftime("%Y-%m-%d")
        df = self.frame(symbol, warm_start, curr_date)
        if df.empty:
            return f"<no stored price data for {symbol} up to {curr_date}: snapshot unavailable>"
        stats = wrap(df.copy())
        latest = df.iloc[-1]
        lines = [
            f"## Verified market data snapshot for {symbol.upper()}",
            "",
            f"- Requested analysis date: {curr_date}",
            f"- Latest trading row used: {latest['Date']}",
            "- Rows after the requested analysis date are excluded.",
            "",
            "### Latest verified OHLCV row",
            "",
            "| Field | Value |",
            "|---|---:|",
        ]
        lines += [
            f"| {f} | {_fmt(float(latest[f]))} |"
            for f in ("Open", "High", "Low", "Close", "Volume")
        ]
        lines += [
            "",
            "### Verified technical indicators (latest row)",
            "",
            "| Indicator | Value |",
            "|---|---:|",
        ]
        for name in SNAPSHOT_INDICATORS:
            try:
                lines.append(f"| {name} | {_fmt(float(stats[name].iloc[-1]))} |")
            except Exception as exc:  # noqa: BLE001 - one bad indicator must not sink the snapshot
                lines.append(f"| {name} | N/A ({type(exc).__name__}) |")
        recent = df.tail(max(1, min(int(look_back_days), 30)))
        lines += [
            "",
            f"### Recent verified closes (last {len(recent)} rows)",
            "",
            "| Date | Close |",
            "|---|---:|",
        ]
        lines += [
            f"| {d} | {_fmt(float(c))} |"
            for d, c in zip(recent["Date"], recent["Close"])
        ]
        lines += [
            "",
            "Use this snapshot as the source of truth for exact price and indicator claims; "
            "flag conflicts with other tool output rather than reconciling them.",
        ]
        return "\n".join(lines)

    # -- LangChain tools ------------------------------------------------------------

    def as_tools(self) -> tuple:
        toolkit = self

        @tool
        def get_stock_data(
            start_date: Annotated[str, "Start date in yyyy-mm-dd format"],
            end_date: Annotated[str, "End date in yyyy-mm-dd format"],
            symbol: Annotated[str, InjectedState("company_of_interest")] = "",
            trade_date: Annotated[str, InjectedState("trade_date")] = "",
        ) -> str:
            """Retrieve daily OHLCV price data for the instrument under analysis, as CSV."""
            return serve_window(
                "get_stock_data",
                (start_date, end_date),
                trade_date,
                lambda start, end: toolkit.stock_data(symbol, start, end),
            )

        @tool
        def get_indicators(  # noqa: PLR0913 - the tool's schema args plus the two injected state fields
            indicator: Annotated[
                str, "A technical indicator name such as 'rsi' or 'macd'"
            ],
            curr_date: Annotated[str, "The current trading date, yyyy-mm-dd"],
            look_back_days: Annotated[int, "How many days of values to return"] = 30,
            symbol: Annotated[str, InjectedState("company_of_interest")] = "",
            trade_date: Annotated[str, InjectedState("trade_date")] = "",
        ) -> str:
            """Retrieve values of one technical indicator for the instrument under analysis."""
            return toolkit.indicators(
                symbol,
                indicator,
                as_of(curr_date, trade_date) or trade_date,
                look_back_days,
            )

        @tool
        def get_verified_market_snapshot(
            curr_date: Annotated[str, "The current trading date, yyyy-mm-dd"],
            look_back_days: Annotated[int, "Recent rows to include"] = 30,
            symbol: Annotated[str, InjectedState("company_of_interest")] = "",
            trade_date: Annotated[str, InjectedState("trade_date")] = "",
        ) -> str:
            """Ground-truth snapshot: latest OHLCV row, common indicators and recent closes.
            Call it before making exact price or indicator claims."""
            return toolkit.snapshot(
                symbol, as_of(curr_date, trade_date) or trade_date, look_back_days
            )

        return (get_stock_data, get_indicators, get_verified_market_snapshot)
