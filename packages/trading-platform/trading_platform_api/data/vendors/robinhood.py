"""Research data from Robinhood's Trading MCP server (robinhood-trading 1.21.1).

Read-only market-data tools: daily bars (stocks and indexes), earnings, reported
financials, analyst ratings, today's fundamentals, technical indicators and
politician trades. Every method is point-in-time for its ``as_of`` date:

* bars and indicators stop at ``as_of``
* earnings show actual EPS only for reports dated on or before ``as_of``
* financials show only periods that ended ``QUARTER_LAG_DAYS`` (quarterly) or
  ``ANNUAL_LAG_DAYS`` (annual) before ``as_of``: Robinhood dates them by period
  end, not by filing, and companies file weeks later
* politician trades are filtered by disclosure date, not trade date
* analyst ratings and today's fundamentals exist only live, so a past ``as_of``
  is told so rather than served today's values
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from ...core.market_data import PriceBar
from ..date_window import is_historical, withhold_live_profile
from ..errors import NoMarketDataError, VendorUnavailableError
from ..symbols import normalize_symbol

QUARTER_LAG_DAYS = 45
ANNUAL_LAG_DAYS = 90
# Index tickers the router may be asked for, by the names other vendors use.
INDEX_SYMBOLS = {
    "^GSPC": "SPX",
    "SPX": "SPX",
    "^SPX": "SPX",
    "^NDX": "NDX",
    "NDX": "NDX",
    "^VIX": "VIX",
    "VIX": "VIX",
    "^RUT": "RUT",
    "RUT": "RUT",
    "^DJI": "DJX",
    "DJX": "DJX",
}
INDICATORS = (
    "ema",
    "sma",
    "rsi",
    "momentum",
    "roc",
    "cci",
    "williams_r",
    "atr",
    "mfi",
    "adx",
    "donchian_channels",
    "bollinger_bands",
    "macd",
    "keltner_channels",
    "supertrend",
    "vwap",
    "obv",
    "pivot_points",
)

ToolCall = Callable[[str, dict[str, Any]], dict[str, Any]]


def _num(value: Any) -> float | None:
    try:
        return None if value in (None, "") else float(value)
    except (TypeError, ValueError):
        return None


def _day(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _fmt(value: Any) -> str:
    number = _num(value)
    if number is None:
        return "n/a"
    if abs(number) >= 1e9:
        return f"{number / 1e9:,.2f}B"
    if abs(number) >= 1e6:
        return f"{number / 1e6:,.2f}M"
    return f"{number:,.4f}".rstrip("0").rstrip(".")


@dataclass(frozen=True)
class IndicatorQuery:
    """One technical indicator through a date: its name, how many daily values to
    return, and the lookback period in bars (None for the indicator's default)."""

    indicator: str
    as_of_date: str
    look_back_days: int = 30
    period: int | None = None


class RobinhoodResearchVendor:
    name = "robinhood"

    def __init__(self, call: ToolCall):
        """``call(tool_name, arguments)`` returns the tool's reply (``{"data": ..., "guide": ...}``)."""
        self._call_tool = call
        self._index_ids: dict[str, str] = {}

    @classmethod
    def from_env(cls) -> "RobinhoodResearchVendor":
        from ...broker.factory import robinhood_transport_from_env

        return cls(robinhood_transport_from_env().call_tool_sync)

    def _call(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        from ...broker.gateway import MCPTransportError
        from ...broker.mcp.client import MCPProtocolError

        try:
            raw = self._call_tool(tool, args)
        except (MCPTransportError, MCPProtocolError, OSError) as exc:
            raise VendorUnavailableError(f"Robinhood {tool}: {exc}") from exc
        data = raw.get("data", raw) if isinstance(raw, dict) else {}
        return data if isinstance(data, dict) else {}

    # -- bars (OHLCVVendor) ---------------------------------------------------------

    def fetch_bars(self, symbol: str, start: str, end: str) -> list[PriceBar]:
        """As-traded daily bars for ``[start, end]``; index tickers read index values."""
        end_exclusive = (date.fromisoformat(end) + timedelta(days=1)).isoformat()
        index = INDEX_SYMBOLS.get(symbol.upper())
        if index:
            return self._index_bars(symbol, index, start, end_exclusive)
        canonical = normalize_symbol(symbol)
        data = self._call(
            "get_equity_historicals",
            {
                "symbols": [canonical],
                "start_time": start,
                "end_time": end_exclusive,
                "interval": "day",
                "adjustment_type": "none",
            },
        )
        bars = []
        for result in data.get("results") or []:
            for bar in result.get("bars") or []:
                if bar.get("interpolated"):
                    continue
                values = [
                    _num(bar.get(k))
                    for k in ("open_price", "high_price", "low_price", "close_price")
                ]
                if None in values:
                    continue
                bars.append(
                    PriceBar(
                        symbol=canonical,
                        timestamp=datetime.fromisoformat(
                            bar["begins_at"].replace("Z", "+00:00")
                        ),
                        open=values[0],
                        high=values[1],
                        low=values[2],
                        close=values[3],
                        volume=_num(bar.get("volume")) or 0.0,
                        price_basis="as_traded",
                    )
                )
        if not bars:
            raise NoMarketDataError(
                symbol, canonical, f"Robinhood has no daily bars {start}..{end}"
            )
        return bars

    def _index_bars(
        self, symbol: str, index: str, start: str, end_exclusive: str
    ) -> list[PriceBar]:
        if index not in self._index_ids:
            found = self._call("get_indexes", {"symbols": index}).get("indexes") or []
            match = next(
                (
                    i
                    for i in found
                    if str(i.get("symbol", "")).upper() == index and i.get("id")
                ),
                None,
            )
            if match is None:
                raise NoMarketDataError(symbol, index, "Robinhood lists no such index")
            self._index_ids[index] = match["id"]
        bars, cursor = [], date.fromisoformat(start)
        stop = date.fromisoformat(end_exclusive)
        while (
            cursor < stop
        ):  # the index tool allows at most ~4 years of daily bars per call
            chunk_end = min(stop, cursor + timedelta(days=1400))
            data = self._call(
                "get_index_historicals",
                {
                    "instrument_ids": [self._index_ids[index]],
                    "start_time": cursor.isoformat(),
                    "end_time": chunk_end.isoformat(),
                    "interval": "day",
                },
            )
            for result in data.get("results") or []:
                for bar in result.get("bars") or []:
                    values = [
                        _num(bar.get(k))
                        for k in (
                            "open_value",
                            "high_value",
                            "low_value",
                            "close_value",
                        )
                    ]
                    if bar.get("interpolated") or None in values:
                        continue
                    bars.append(
                        PriceBar(
                            symbol=symbol.upper(),
                            timestamp=datetime.fromisoformat(
                                bar["begins_at"].replace("Z", "+00:00")
                            ),
                            open=values[0],
                            high=values[1],
                            low=values[2],
                            close=values[3],
                            volume=0.0,
                            price_basis="as_traded",
                        )
                    )
            cursor = chunk_end
        if not bars:
            raise NoMarketDataError(
                symbol, index, f"Robinhood has no index bars {start}..{end_exclusive}"
            )
        return bars

    # -- research text ----------------------------------------------------------------

    def earnings(self, ticker: str, as_of_date: str) -> str:
        canonical = normalize_symbol(ticker)
        as_of = date.fromisoformat(as_of_date)
        results = (
            self._call("get_earnings_results", {"symbol": canonical}).get("results")
            or []
        )
        if not results:
            raise NoMarketDataError(ticker, canonical, "no earnings history")
        lines, upcoming = [], None
        for item in results:  # ascending: oldest first
            report = item.get("report") or {}
            eps = item.get("eps") or {}
            when = _day(report.get("date"))
            label = f"FY{item.get('year')} Q{item.get('quarter')}"
            if when is None:
                continue
            if when <= as_of and eps.get("actual") not in (None, ""):
                estimate, actual = _num(eps.get("estimate")), _num(eps.get("actual"))
                surprise = (
                    f"{(actual - estimate) / abs(estimate) * 100:+.1f}%"
                    if estimate and actual is not None
                    else "n/a"
                )
                lines.append(
                    f"| {label} | {when} {report.get('timing') or ''} | {_fmt(estimate)} | {_fmt(actual)} | "
                    f"{surprise} |"
                )
            elif when > as_of and upcoming is None and not is_historical(as_of_date):
                upcoming = (
                    f"{label} expected {when} {report.get('timing') or ''}".strip()
                    + ("" if report.get("verified") else " (tentative)")
                )
        out = [
            f"# Earnings history for {canonical} (point-in-time as of {as_of_date}; source: Robinhood)",
            "",
            "| Quarter | Reported | EPS estimate | EPS actual | Surprise |",
            "|---|---|---|---|---|",
            *lines,
        ]
        if not lines:
            out.append("| (no report on or before this date) | | | | |")
        if upcoming:
            out += ["", f"Next report: {upcoming}"]
        return "\n".join(out)

    def financials(self, ticker: str, freq: str, as_of_date: str) -> str:
        canonical = normalize_symbol(ticker)
        period = "annual" if (freq or "").lower().startswith("annual") else "quarterly"
        lag = ANNUAL_LAG_DAYS if period == "annual" else QUARTER_LAG_DAYS
        as_of = date.fromisoformat(as_of_date)
        results = (
            self._call(
                "get_financials",
                {"symbols": [canonical], "period": period, "limit": 12},
            ).get("results")
            or []
        )
        rows = (results[0] or {}).get("financials") if results else None
        if not rows:
            raise NoMarketDataError(ticker, canonical, "no reported financials")
        kept = [
            r
            for r in rows
            if (_day(r.get("period_end_date")) or as_of) + timedelta(days=lag) <= as_of
        ][:8]
        out = [
            f"# Reported financials for {canonical} ({period}; point-in-time as of {as_of_date}; source: Robinhood)",
            f"Periods ending within {lag} days of the date are omitted: Robinhood dates figures by period end, "
            "and companies file weeks later.",
            "",
            "| Period end | Fiscal | Revenue | Gross profit | Net income | Net margin % |",
            "|---|---|---|---|---|---|",
        ]
        for r in kept:
            fiscal = f"FY{r.get('fiscal_year')}" + (
                f" Q{r['fiscal_quarter']}" if r.get("fiscal_quarter") else ""
            )
            out.append(
                f"| {r.get('period_end_date')} | {fiscal} | {_fmt(r.get('revenue'))} | "
                f"{_fmt(r.get('gross_profit'))} | {_fmt(r.get('net_income'))} | {_fmt(r.get('net_margin'))} |"
            )
        if not kept:
            out.append(
                "| (no period old enough to have been filed by this date) | | | | | |"
            )
        return "\n".join(out)

    def analyst_ratings(self, ticker: str, as_of_date: str | None) -> str:
        canonical = normalize_symbol(ticker)
        if is_historical(as_of_date):
            return (
                f"# Analyst ratings for {canonical}\n# Point-in-time as of: {as_of_date}\n\n"
                "Withheld for this date: Robinhood serves only today's ratings and price targets, which would "
                f"put post-decision information into a {as_of_date} analysis."
            )
        results = (
            self._call("get_equity_analyst_ratings", {"symbols": [canonical]}).get(
                "results"
            )
            or []
        )
        ratings = (results[0] or {}).get("ratings") if results else None
        if not ratings:
            raise NoMarketDataError(ticker, canonical, "no analyst coverage")
        buy, hold, sell = (
            int(_num(ratings.get(k)) or 0)
            for k in ("num_buy_ratings", "num_hold_ratings", "num_sell_ratings")
        )
        targets = [
            ratings.get(k)
            for k in ("low_price_target", "mean_price_target", "high_price_target")
        ]
        target_line = (
            "Price targets: not available"
            if all(t in (None, "") for t in targets)
            else f"Price targets: low {_fmt(targets[0])}, mean {_fmt(targets[1])}, high {_fmt(targets[2])}"
        )
        return (
            f"# Analyst ratings for {canonical} (as of {ratings.get('updated_at', 'today')}; source: Robinhood)\n\n"
            f"Buy {buy} / Hold {hold} / Sell {sell} ({buy + hold + sell} analysts)\n{target_line}"
        )

    def fundamentals(self, ticker: str, as_of_date: str | None) -> str:
        canonical = normalize_symbol(ticker)
        withheld = withhold_live_profile(as_of_date, canonical)
        if withheld:
            return withheld
        results = (
            self._call("get_equity_fundamentals", {"symbols": [canonical]}).get(
                "results"
            )
            or []
        )
        info = results[0] if results else None
        if not info:
            raise NoMarketDataError(ticker, canonical, "no fundamentals")
        fields = [
            ("Sector", info.get("sector")),
            ("Industry", info.get("industry")),
            ("Market cap", _fmt(info.get("market_cap"))),
            ("P/E", _fmt(info.get("pe_ratio"))),
            ("P/B", _fmt(info.get("pb_ratio"))),
            ("Dividend yield %", _fmt(info.get("dividend_yield"))),
            (
                "52-week high",
                f"{_fmt(info.get('high_52_weeks'))} on {info.get('high_52_weeks_date')}",
            ),
            (
                "52-week low",
                f"{_fmt(info.get('low_52_weeks'))} on {info.get('low_52_weeks_date')}",
            ),
            ("Average volume (30d)", _fmt(info.get("average_volume_30_days"))),
            ("Shares outstanding", _fmt(info.get("shares_outstanding"))),
        ]
        return (
            f"# Company fundamentals for {canonical} (today; source: Robinhood)\n\n"
            + "\n".join(
                f"{label}: {value}"
                for label, value in fields
                if value not in (None, "", "n/a")
            )
        )

    def technical_indicator(self, ticker: str, query: IndicatorQuery) -> str:
        canonical = normalize_symbol(ticker)
        as_of_date, look_back_days = query.as_of_date, query.look_back_days
        period = query.period
        indicator = query.indicator.strip().lower()
        if indicator not in INDICATORS:
            return f"Unknown indicator {indicator!r}; choose one of: {', '.join(INDICATORS)}"
        as_of = date.fromisoformat(as_of_date)
        warmup = max(60, 3 * (period or 26))
        args = {
            "symbols": [canonical],
            "type": indicator,
            "interval": "day",
            "start_time": (as_of - timedelta(days=look_back_days + warmup)).isoformat(),
            "end_time": (as_of + timedelta(days=1)).isoformat(),
            "output": f"last:{max(1, look_back_days)}",
        }
        if period is not None and indicator not in {
            "macd",
            "vwap",
            "obv",
            "pivot_points",
        }:
            args["period"] = period
        results = (
            self._call("get_equity_technical_indicators", args).get("results") or []
        )
        indicators = (results[0] or {}).get("indicators") if results else None
        if not indicators:
            raise NoMarketDataError(ticker, canonical, f"no {indicator} values")
        lines = [
            f"# {indicator.upper()} for {canonical}, daily, through {as_of_date} (source: Robinhood)"
        ]
        for series in indicators:
            lines.append(
                f"## {series.get('type', indicator)} {series.get('params') or ''}".rstrip()
            )
            for point in series.get("series") or []:
                when = _day(point.get("begins_at"))
                if when is None or when > as_of:
                    continue
                values = {k: v for k, v in point.items() if k != "begins_at"}
                rendered = ", ".join(f"{k}={_fmt(v)}" for k, v in values.items())
                lines.append(f"{when}: {rendered}")
        return "\n".join(lines)

    def politician_trade_rows(self, ticker: str) -> list[dict[str, Any]]:
        """Every disclosed politician trade in ``ticker`` as served (for ingestion)."""
        canonical = normalize_symbol(ticker)
        trades = (
            self._call("get_politician_trades", {"equity_symbol": canonical}).get(
                "trades"
            )
            or []
        )
        return [t for t in trades if isinstance(t, dict)]

    def politician_trades(
        self, ticker: str, as_of_date: str | None, limit: int = 15
    ) -> str:
        canonical = normalize_symbol(ticker)
        trades = (
            self._call("get_politician_trades", {"equity_symbol": canonical}).get(
                "trades"
            )
            or []
        )
        cutoff = date.fromisoformat(as_of_date) if as_of_date else None
        kept = [
            t
            for t in trades
            if cutoff is None
            or (
                (_day(t.get("disclosure_date")) or cutoff) <= cutoff
                and t.get("disclosure_date")
            )
        ]
        out = [
            f"# Disclosed politician trades in {canonical} (source: Tip Ranks via Robinhood; "
            f"disclosed on or before {as_of_date or 'today'})",
            "Amounts are disclosed ranges; disclosures lag trades by up to 45 days. Historical information, "
            "not a signal of current positioning.",
            "",
            "| Traded | Disclosed | Politician | Party | Type | Amount range |",
            "|---|---|---|---|---|---|",
        ]
        for t in kept[:limit]:
            amount = t.get("amount_range") or {}
            out.append(
                f"| {t.get('transaction_date')} | {t.get('disclosure_date')} | {t.get('politician_name')} | "
                f"{t.get('party')} | {t.get('transaction_type')} | "
                f"${_fmt(amount.get('min'))}-${_fmt(amount.get('max'))} |"
            )
        if not kept:
            out.append("| (none disclosed by this date) | | | | | |")
        return "\n".join(out)
