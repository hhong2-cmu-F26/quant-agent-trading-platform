from datetime import UTC, datetime, timedelta

import pytest

from trading_platform_api.data.date_window import (
    as_of,
    as_of_window,
    in_window,
    is_historical,
)
from trading_platform_api.data.errors import (
    NoMarketDataError,
    VendorError,
    VendorUnavailableError,
)
from trading_platform_api.data.symbols import normalize_symbol, safe_ticker_component


def test_as_of_clamps_future_dates_to_trade_date():
    assert as_of("2025-03-10", "2025-03-05") == "2025-03-05"
    assert as_of("2025-03-01", "2025-03-05") == "2025-03-01"
    assert as_of("not-a-date", "2025-03-05") == "2025-03-05"
    assert as_of("2025-03-10", "") == "2025-03-10"


def test_as_of_window_moves_future_window_back_keeping_length():
    assert as_of_window("2025-03-10", "2025-03-20", "2025-03-05") == (
        "2025-02-23",
        "2025-03-05",
    )
    assert as_of_window("2025-02-01", "2025-03-20", "2025-03-05") == (
        "2025-02-01",
        "2025-03-05",
    )


def test_as_of_serves_canonical_dates():
    # "2025-3-4" would compare as later than "2025-03-10" as a string.
    assert as_of("2025-3-4", "2025-03-10") == "2025-03-04"
    assert as_of_window("2025-3-1", "2025-3-4", "2025-03-10") == (
        "2025-03-01",
        "2025-03-04",
    )


def test_as_of_window_refuses_a_window_it_cannot_read():
    with pytest.raises(ValueError, match="is not a date"):
        as_of_window("last week", "2025-03-04", "2025-03-10")
    with pytest.raises(ValueError, match="is after end_date"):
        as_of_window("2025-03-04", "2025-03-01", "2025-03-10")
    # An unreadable end still reads as the run date.
    assert as_of_window("2025-03-01", "today", "2025-03-10") == (
        "2025-03-01",
        "2025-03-10",
    )


def test_tools_send_a_bad_window_back_to_the_model():
    from trading_platform_api.research.tools.research_tools import build_news_tools

    get_news = next(t for t in build_news_tools(vendor=None) if t.name == "get_news")
    reply = get_news.func(
        start_date="2025-03-04",
        end_date="2025-03-01",
        ticker="AAPL",
        trade_date="2025-03-10",
    )
    assert reply.startswith("<get_news:") and "earlier date first" in reply


def test_in_window_is_half_open_and_drops_undated_items_from_past_windows():
    start = datetime(2025, 3, 1, tzinfo=UTC)
    end = datetime(2025, 3, 5, tzinfo=UTC)
    assert in_window(datetime(2025, 3, 5, 23, 59, tzinfo=UTC), start, end)
    assert not in_window(datetime(2025, 3, 6, tzinfo=UTC), start, end)
    assert not in_window(None, start, end)
    assert in_window(None, start, datetime.now(UTC))


def test_is_historical():
    assert is_historical("2000-01-01")
    assert not is_historical(
        (datetime.now(UTC) + timedelta(days=2)).strftime("%Y-%m-%d")
    )


def test_error_hierarchy():
    assert issubclass(NoMarketDataError, VendorError)
    assert issubclass(VendorUnavailableError, VendorError)
    assert "queried as" in str(NoMarketDataError("spx", "^GSPC"))


def test_symbol_normalization_and_safety():
    assert normalize_symbol(" aapl ") == "AAPL"
    assert normalize_symbol("SPX500") == "^GSPC"
    assert safe_ticker_component("BRK.B") == "BRK.B"
    for bad in ("../etc", "a/b", ""):
        with pytest.raises(ValueError):
            safe_ticker_component(bad)


def test_today_is_the_market_date_not_the_host_date(monkeypatch):
    # 7:30 PM in New York is already the next day in UTC; today's run must not look historical.
    from trading_platform_api.data import date_window

    monkeypatch.setattr(date_window, "market_today", lambda: "2026-12-06")
    assert date_window.get_current_date() == "2026-12-06"
    assert not date_window.is_historical("2026-12-06")
    assert date_window.is_historical("2026-12-05")
