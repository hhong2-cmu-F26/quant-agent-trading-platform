"""Yahoo Finance news and fundamentals, point-in-time."""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from ..date_window import (
    DateRange,
    coverage_gap,
    in_window,
    withhold_live_profile,
    withhold_undated_statements,
    withhold_undisclosed_trades,
)
from ..errors import NoMarketDataError
from ..symbols import normalize_symbol
from .yahoo import yf_retry

DEFAULT_GLOBAL_QUERIES = (
    "stock market",
    "Federal Reserve",
    "inflation",
    "economy",
    "earnings",
)


def _yf_ticker(symbol: str):
    import yfinance as yf

    return yf.Ticker(symbol)


def _yf_search(query: str, news_count: int):
    import yfinance as yf

    return yf.Search(query=query, news_count=news_count, enable_fuzzy_query=True).news


def extract_article(article: dict) -> dict:
    """Flatten yfinance's nested or flat article shape; ``pub_date`` is UTC-aware or None."""
    if "content" in article:
        content = article["content"]
        url = content.get("canonicalUrl") or content.get("clickThroughUrl") or {}
        pub_date = None
        if content.get("pubDate"):
            with contextlib.suppress(ValueError, AttributeError):
                pub_date = datetime.fromisoformat(
                    content["pubDate"].replace("Z", "+00:00")
                )
        return {
            "title": content.get("title", "No title"),
            "summary": content.get("summary", ""),
            "publisher": (content.get("provider") or {}).get("displayName", "Unknown"),
            "link": url.get("url", ""),
            "pub_date": pub_date,
        }
    pub_date = None
    if article.get("providerPublishTime"):
        with contextlib.suppress(ValueError, OSError, TypeError):
            pub_date = datetime.fromtimestamp(article["providerPublishTime"], tz=UTC)
    return {
        "title": article.get("title", "No title"),
        "summary": article.get("summary", ""),
        "publisher": article.get("publisher", "Unknown"),
        "link": article.get("link", ""),
        "pub_date": pub_date,
    }


def _render(articles: list[dict]) -> str:
    out = ""
    for data in articles:
        out += f"### {data['title']} (source: {data['publisher']})\n"
        if data["summary"]:
            out += f"{data['summary']}\n"
        if data["link"]:
            out += f"Link: {data['link']}\n"
        out += "\n"
    return out


@dataclass
class YahooResearchVendor:
    ticker_factory: Callable[[str], Any] = _yf_ticker
    search: Callable[[str, int], list] = _yf_search
    news_article_limit: int = 20
    global_news_article_limit: int = 10
    global_news_lookback_days: int = 7
    global_news_queries: tuple[str, ...] = field(default=DEFAULT_GLOBAL_QUERIES)

    def news_articles(self, ticker: str) -> list[dict]:
        """The ticker's recent articles as served, flattened; ``pub_date`` may be None."""
        canonical = normalize_symbol(ticker)
        raw = (
            yf_retry(
                lambda: self.ticker_factory(canonical).get_news(
                    count=self.news_article_limit
                )
            )
            or []
        )
        return [extract_article(a) for a in raw]

    def news(self, ticker: str, start_date: str, end_date: str) -> str:
        start_dt, end_dt = (
            datetime.strptime(d, "%Y-%m-%d") for d in (start_date, end_date)
        )
        articles = self.news_articles(ticker)
        kept = [a for a in articles if in_window(a["pub_date"], start_dt, end_dt)]
        if not kept:
            gap = coverage_gap(
                (a["pub_date"] for a in articles),
                DateRange(start_date, end_date),
                "Yahoo Finance news",
                f"news for {ticker}",
            )
            return (
                gap or f"No news found for {ticker} between {start_date} and {end_date}"
            )
        return f"## {ticker} News, from {start_date} to {end_date}:\n\n{_render(kept)}"

    def global_news(
        self,
        as_of_date: str,
        look_back_days: int | None = None,
        limit: int | None = None,
    ) -> str:
        look_back_days = look_back_days or self.global_news_lookback_days
        limit = limit or self.global_news_article_limit
        curr_dt = datetime.strptime(as_of_date, "%Y-%m-%d")
        start_dt = curr_dt - timedelta(days=look_back_days)
        start_date = start_dt.strftime("%Y-%m-%d")
        kept, seen = [], set()
        for query in self.global_news_queries:
            found = yf_retry(lambda q=query: self.search(q, limit)) or []
            for article in found:
                data = extract_article(article)
                if (
                    in_window(data["pub_date"], start_dt, curr_dt)
                    and data["title"]
                    and data["title"] not in seen
                ):
                    seen.add(data["title"])
                    kept.append(data)
            if len(kept) >= limit:
                break
        if not kept:
            gap = coverage_gap(
                (),
                DateRange(start_date, as_of_date),
                "Yahoo Finance global news",
                "market news",
            )
            return gap or f"No global news found between {start_date} and {as_of_date}"
        return f"## Global Market News, from {start_date} to {as_of_date}:\n\n{_render(kept[:limit])}"

    def fundamentals(self, ticker: str, as_of_date: str | None = None) -> str:
        canonical = normalize_symbol(ticker)
        withheld = withhold_live_profile(as_of_date, canonical)
        if withheld:
            return withheld
        info = yf_retry(lambda: self.ticker_factory(canonical).info) or {}
        dividend_yield, debt_to_equity = (
            info.get("dividendYield"),
            info.get("debtToEquity"),
        )
        fields = [
            ("Name", info.get("longName")),
            ("Sector", info.get("sector")),
            ("Industry", info.get("industry")),
            ("Market Cap", info.get("marketCap")),
            ("PE Ratio (TTM)", info.get("trailingPE")),
            ("Forward PE", info.get("forwardPE")),
            ("PEG Ratio", info.get("pegRatio")),
            ("Price to Book", info.get("priceToBook")),
            ("EPS (TTM)", info.get("trailingEps")),
            ("Forward EPS", info.get("forwardEps")),
            (
                "Dividend Yield",
                None if dividend_yield is None else f"{dividend_yield}%",
            ),
            ("Beta", info.get("beta")),
            ("52 Week High", info.get("fiftyTwoWeekHigh")),
            ("52 Week Low", info.get("fiftyTwoWeekLow")),
            ("Revenue (TTM)", info.get("totalRevenue")),
            ("Gross Profit", info.get("grossProfits")),
            ("EBITDA", info.get("ebitda")),
            ("Net Income", info.get("netIncomeToCommon")),
            ("Profit Margin", info.get("profitMargins")),
            ("Operating Margin", info.get("operatingMargins")),
            ("Return on Equity", info.get("returnOnEquity")),
            (
                "Debt to Equity",
                None
                if debt_to_equity is None
                else f"{debt_to_equity}% ({debt_to_equity / 100:.2f}x)",
            ),
            ("Current Ratio", info.get("currentRatio")),
            ("Free Cash Flow", info.get("freeCashflow")),
        ]
        lines = [f"{label}: {value}" for label, value in fields if value is not None]
        if not lines:
            raise NoMarketDataError(ticker, canonical, "no fundamental fields")
        return f"# Company Fundamentals for {canonical}\n\n" + "\n".join(lines)

    def statement(
        self,
        ticker: str,
        kind: str,
        freq: str = "quarterly",
        as_of_date: str | None = None,
    ) -> str:
        titles = {
            "balance_sheet": (
                "Balance Sheet",
                "quarterly_balance_sheet",
                "balance_sheet",
            ),
            "cashflow": ("Cash Flow", "quarterly_cashflow", "cashflow"),
            "income_statement": (
                "Income Statement",
                "quarterly_income_stmt",
                "income_stmt",
            ),
        }
        title, quarterly_attr, annual_attr = titles[kind]
        canonical = normalize_symbol(ticker)
        withheld = withhold_undated_statements(as_of_date, canonical, title)
        if withheld:
            return withheld
        attr = (
            quarterly_attr
            if (freq or "quarterly").lower() == "quarterly"
            else annual_attr
        )
        data = yf_retry(lambda: getattr(self.ticker_factory(canonical), attr))
        if data is None or data.empty:
            raise NoMarketDataError(ticker, canonical, f"no {title.lower()} data")
        return f"# {title} data for {canonical} ({freq})\n" + data.to_csv()

    def insider_transactions(self, ticker: str, as_of_date: str | None = None) -> str:
        canonical = normalize_symbol(ticker)
        withheld = withhold_undisclosed_trades(as_of_date, canonical)
        if withheld:
            return withheld
        data = yf_retry(lambda: self.ticker_factory(canonical).insider_transactions)
        if data is None or data.empty:
            return f"No insider transactions reported for symbol '{canonical}'"
        return f"# Insider Transactions data for {canonical}\n" + data.to_csv()

    def holders(self, ticker: str) -> list[dict]:
        """Today's top institutional and mutual-fund holders, as Yahoo serves them.

        Each row: holder, type (institution or fund), pct_held, shares and
        date_reported (YYYY-MM-DD, or None).
        """
        canonical = normalize_symbol(ticker)
        rows: list[dict] = []
        for attr, holder_type in (
            ("institutional_holders", "institution"),
            ("mutualfund_holders", "fund"),
        ):
            data = yf_retry(lambda a=attr: getattr(self.ticker_factory(canonical), a))
            if data is None or getattr(data, "empty", True):
                continue
            for record in data.to_dict("records"):
                name = str(record.get("Holder") or "").strip()
                if not name:
                    continue
                reported = record.get("Date Reported")
                rows.append(
                    {
                        "holder": name,
                        "type": holder_type,
                        "pct_held": _number(record.get("pctHeld")),
                        "shares": _number(record.get("Shares")),
                        "date_reported": _day_text(reported),
                    }
                )
        return rows

    def company_profile(self, ticker: str) -> dict:
        return (
            yf_retry(lambda: self.ticker_factory(normalize_symbol(ticker)).info) or {}
        )


def _day_text(value: Any) -> str | None:
    """YYYY-MM-DD from a timestamp or date string; None when missing (NaN or NaT)."""
    if value is None or value != value:  # NaN and NaT are not equal to themselves
        return None
    if hasattr(value, "date"):
        return value.date().isoformat()
    return str(value)[:10] or None


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if number != number else number  # NaN means not reported
