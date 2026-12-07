from datetime import UTC, datetime, timedelta

import pandas as pd

from trading_platform_api.data.errors import VendorUnavailableError
from trading_platform_api.data.vendors.yahoo_research import (
    YahooResearchVendor,
    extract_article,
)
from trading_platform_api.research.tools.research_tools import (
    build_fundamentals_tools,
    build_news_tools,
)


def _article(title, when):
    return {
        "content": {
            "title": title,
            "summary": "s",
            "provider": {"displayName": "Wire"},
            "pubDate": when.isoformat().replace("+00:00", "Z"),
        }
    }


class _Ticker:
    def __init__(self, news=(), info=None, stmt=None):
        self._news, self.info = list(news), info or {}
        self.quarterly_balance_sheet = stmt if stmt is not None else pd.DataFrame()
        self.insider_transactions = pd.DataFrame()

    def get_news(self, count):
        return self._news


def test_news_is_trimmed_to_the_window():
    now = datetime.now(UTC)
    news = [
        _article("old", now - timedelta(days=3)),
        _article("future", now + timedelta(days=3)),
    ]
    vendor = YahooResearchVendor(ticker_factory=lambda s: _Ticker(news=news))
    end = now.strftime("%Y-%m-%d")
    start = (now - timedelta(days=7)).strftime("%Y-%m-%d")
    out = vendor.news("AAPL", start, end)
    assert "old" in out and "future" not in out


def test_news_tool_clamps_window_to_trade_date():
    seen = {}

    class V(YahooResearchVendor):
        def news(self, ticker, start, end):
            seen["args"] = (ticker, start, end)
            return "ok"

    get_news = build_news_tools(V())[0]
    get_news.func("2025-01-01", "2025-02-01", ticker="AAPL", trade_date="2025-01-10")
    assert seen["args"] == ("AAPL", "2025-01-01", "2025-01-10")


def test_historical_fundamentals_and_statements_are_withheld():
    vendor = YahooResearchVendor(
        ticker_factory=lambda s: _Ticker(info={"longName": "Apple"})
    )
    assert "withheld" in vendor.fundamentals("AAPL", "2020-01-02")
    assert "withheld" in vendor.statement(
        "AAPL", "balance_sheet", "quarterly", "2020-01-02"
    )
    assert "Apple" in vendor.fundamentals("AAPL", None)


def test_tools_turn_vendor_errors_into_explicit_messages():
    def boom(symbol):
        raise VendorUnavailableError("down")

    class T:
        @property
        def info(self):
            raise VendorUnavailableError("down")

    vendor = YahooResearchVendor(ticker_factory=lambda s: T())
    get_fundamentals = build_fundamentals_tools(vendor)[0]
    out = get_fundamentals.func("2099-01-01", ticker="AAPL", trade_date="")
    assert "unavailable" in out
    names = [t.name for t in build_fundamentals_tools(vendor)]
    assert names == [
        "get_fundamentals",
        "get_balance_sheet",
        "get_cashflow",
        "get_income_statement",
        "get_insider_transactions",
    ]


def test_extract_flat_article_is_utc():
    data = extract_article({"title": "t", "providerPublishTime": 1_700_000_000})
    assert data["pub_date"] == datetime.fromtimestamp(1_700_000_000, tz=UTC)
