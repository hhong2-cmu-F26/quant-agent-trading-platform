from datetime import date

from trading_platform_api.data.date_window import market_today

import pytest

from trading_platform_api.data.errors import NoMarketDataError, VendorUnavailableError
from trading_platform_api.data.vendors.robinhood import RobinhoodResearchVendor
from trading_platform_api.research.tools.research_tools import (
    DataSources,
    build_fundamentals_tools,
    build_news_tools,
    build_robinhood_market_tools,
)


def wrap(data):
    return {"data": data, "guide": "..."}


class Replies:
    """Shapes captured from robinhood-trading 1.21.1."""

    def __init__(self):
        self.calls = []

    def __call__(self, tool, args):
        self.calls.append((tool, args))
        if tool == "get_equity_historicals":
            return wrap(
                {
                    "results": [
                        {
                            "symbol": "AAPL",
                            "interval": "day",
                            "bars": [
                                {
                                    "begins_at": "2026-11-20T00:00:00Z",
                                    "open_price": "352.865",
                                    "close_price": "342.56",
                                    "high_price": "354.34",
                                    "low_price": "340.56",
                                    "volume": 80692545,
                                    "session": "reg",
                                },
                                {
                                    "begins_at": "2026-11-21T00:00:00Z",
                                    "open_price": "1",
                                    "close_price": "1",
                                    "high_price": "1",
                                    "low_price": "1",
                                    "volume": 0,
                                    "interpolated": True,
                                },
                            ],
                        }
                    ]
                }
            )
        if tool == "get_indexes":
            return wrap(
                {"indexes": [{"id": "spx-id", "symbol": "SPX", "state": "active"}]}
            )
        if tool == "get_index_historicals":
            return wrap(
                {
                    "results": [
                        {
                            "symbol": "SPX",
                            "bars": [
                                {
                                    "begins_at": "2026-11-25T00:00:00Z",
                                    "open_value": "7060.33",
                                    "high_value": "7199.31",
                                    "low_value": "6970.11",
                                    "close_value": "7182.78",
                                }
                            ],
                        }
                    ]
                }
            )
        if tool == "get_earnings_results":
            return wrap(
                {
                    "results": [
                        {
                            "symbol": "AAPL",
                            "year": 2026,
                            "quarter": 3,
                            "eps": {"estimate": "1.60", "actual": "1.70"},
                            "report": {
                                "date": "2026-07-30",
                                "timing": "pm",
                                "verified": True,
                            },
                        },
                        {
                            "symbol": "AAPL",
                            "year": 2026,
                            "quarter": 4,
                            "eps": {"estimate": "1.80", "actual": "1.90"},
                            "report": {
                                "date": "2026-10-29",
                                "timing": "pm",
                                "verified": True,
                            },
                        },
                        {
                            "symbol": "AAPL",
                            "year": 2027,
                            "quarter": 1,
                            "eps": {"estimate": "2.40", "actual": None},
                            "report": {
                                "date": "2027-01-28",
                                "timing": "pm",
                                "verified": False,
                            },
                        },
                    ]
                }
            )
        if tool == "get_financials":
            return wrap(
                {
                    "results": [
                        {
                            "symbol": "AAPL",
                            "period": "quarterly",
                            "financials": [
                                {
                                    "fiscal_year": 2026,
                                    "fiscal_quarter": 4,
                                    "period_end_date": "2026-09-26",
                                    "revenue": "114477000000",
                                    "gross_profit": "54820000000",
                                    "net_income": "30711000000",
                                    "net_margin": "26.83",
                                },
                                {
                                    "fiscal_year": 2026,
                                    "fiscal_quarter": 3,
                                    "period_end_date": "2026-06-27",
                                    "revenue": "94000000000",
                                    "gross_profit": "44000000000",
                                    "net_income": "23000000000",
                                    "net_margin": "24.5",
                                },
                            ],
                        }
                    ]
                }
            )
        if tool == "get_equity_analyst_ratings":
            return wrap(
                {
                    "results": [
                        {
                            "symbol": "AAPL",
                            "ratings": {
                                "num_buy_ratings": 29,
                                "num_hold_ratings": 13,
                                "num_sell_ratings": 7,
                                "high_price_target": "425",
                                "low_price_target": "250",
                                "mean_price_target": "348.9",
                                "updated_at": "2026-12-05T09:55:20Z",
                            },
                        }
                    ]
                }
            )
        if tool == "get_equity_technical_indicators":
            return wrap(
                {
                    "results": [
                        {
                            "symbol": "AAPL",
                            "indicators": [
                                {
                                    "type": "rsi",
                                    "params": {"period": 14},
                                    "series": [
                                        {
                                            "begins_at": "2026-12-03T00:00:00Z",
                                            "value": 51.2,
                                        },
                                        {
                                            "begins_at": "2026-12-04T00:00:00Z",
                                            "value": 46.9,
                                        },
                                    ],
                                }
                            ],
                        }
                    ]
                }
            )
        if tool == "get_politician_trades":
            return wrap(
                {
                    "trades": [
                        {
                            "politician_name": "Sen. A",
                            "party": "REPUBLICAN",
                            "transaction_type": "BUY",
                            "amount_range": {"min": "1001", "max": "15000"},
                            "transaction_date": "2026-11-09",
                            "disclosure_date": "2026-11-25",
                        },
                        {
                            "politician_name": "Rep. B",
                            "party": "DEMOCRAT",
                            "transaction_type": "SELL",
                            "amount_range": {"min": "15001", "max": "50000"},
                            "transaction_date": "2026-10-01",
                            "disclosure_date": "2026-10-20",
                        },
                    ],
                    "has_more": False,
                }
            )
        if tool == "get_equity_fundamentals":
            return wrap(
                {
                    "results": [
                        {
                            "symbol": "AAPL",
                            "sector": "Electronic Technology",
                            "pe_ratio": "38.5",
                            "market_cap": "5023636218000",
                        }
                    ]
                }
            )
        raise AssertionError(tool)


@pytest.fixture
def vendor():
    replies = Replies()
    return RobinhoodResearchVendor(replies), replies


def test_daily_bars_skip_gap_fill_and_end_inclusively(vendor):
    rh, replies = vendor
    bars = rh.fetch_bars("aapl", "2026-11-20", "2026-11-21")
    assert [(b.timestamp.date(), b.close, b.volume) for b in bars] == [
        (date(2026, 11, 20), 342.56, 80692545)
    ]
    assert replies.calls[-1][1] == {
        "symbols": ["AAPL"],
        "start_time": "2026-11-20",
        "end_time": "2026-11-22",
        "interval": "day",
        "adjustment_type": "none",
    }


def test_index_tickers_read_index_values(vendor):
    rh, replies = vendor
    bars = rh.fetch_bars("^GSPC", "2026-11-25", "2026-11-25")
    assert (bars[0].symbol, bars[0].close) == ("^GSPC", 7182.78)
    assert replies.calls[-1][1]["instrument_ids"] == ["spx-id"]


def test_earnings_show_only_reports_known_by_the_date(vendor):
    rh, _ = vendor
    past = rh.earnings("AAPL", "2026-09-15")
    assert (
        "FY2026 Q3" in past
        and "+6.2%" in past
        and "FY2026 Q4" not in past
        and "Next report" not in past
    )
    live = rh.earnings("AAPL", market_today())
    assert (
        "FY2026 Q4" in live and "FY2027 Q1 expected 2027-01-28 pm (tentative)" in live
    )


def test_financials_wait_for_the_filing_lag(vendor):
    rh, _ = vendor
    assert "2026-09-26" not in rh.financials(
        "AAPL", "quarterly", "2026-10-30"
    )  # 34 days after period end
    text = rh.financials("AAPL", "quarterly", "2026-11-15")
    assert "2026-09-26" in text and "114.48B" in text and "2026-06-27" in text


def test_live_only_data_is_withheld_for_past_dates(vendor):
    rh, replies = vendor
    assert "Withheld" in rh.analyst_ratings("AAPL", "2025-06-01")
    assert "withheld" in rh.fundamentals("AAPL", "2025-06-01")
    assert not any(
        t in {"get_equity_analyst_ratings", "get_equity_fundamentals"}
        for t, _ in replies.calls
    )
    today = market_today()
    assert "Buy 29 / Hold 13 / Sell 7 (49 analysts)" in rh.analyst_ratings(
        "AAPL", today
    )
    assert "P/E: 38.5" in rh.fundamentals("AAPL", today)


def test_politician_trades_filter_by_disclosure_date(vendor):
    rh, _ = vendor
    text = rh.politician_trades("NVDA", "2026-11-01")
    assert (
        "Rep. B" in text and "Sen. A" not in text
    )  # Sen. A traded 11-09 but disclosed 11-25


def test_indicator_stops_at_the_as_of_date(vendor):
    rh, replies = vendor
    text = rh.technical_indicator(
        "AAPL", "RSI", "2026-12-03", look_back_days=5, period=14
    )
    assert "2026-12-03: value=51.2" in text and "2026-12-04" not in text
    args = replies.calls[-1][1]
    assert (
        args["end_time"] == "2026-12-04"
        and args["period"] == 14
        and args["output"] == "last:5"
    )
    assert "Unknown indicator" in rh.technical_indicator(
        "AAPL", "stochrsi", "2026-12-03"
    )


def test_transport_failure_is_a_vendor_outage():
    from trading_platform_api.broker.gateway import MCPTransportError

    def broken(tool, args):
        raise MCPTransportError("MCP HTTP 503")

    with pytest.raises(VendorUnavailableError):
        RobinhoodResearchVendor(broken).fetch_bars("AAPL", "2026-11-20", "2026-11-21")
    empty = RobinhoodResearchVendor(lambda tool, args: wrap({"results": []}))
    with pytest.raises(NoMarketDataError):
        empty.fetch_bars("AAPL", "2026-11-20", "2026-11-21")


def test_agents_get_robinhood_tools_only_when_it_is_on(vendor):
    rh, _ = vendor

    class Yahoo:
        def fundamentals(self, ticker, date):
            from trading_platform_api.data.errors import VendorUnavailableError

            raise VendorUnavailableError("yahoo down")

    off, on = DataSources(yahoo=Yahoo()), DataSources(yahoo=Yahoo(), robinhood=rh)
    assert build_robinhood_market_tools(off) == ()
    assert "get_politician_trades" not in [
        t.name for t in build_news_tools(off.yahoo, off)
    ]
    assert "get_politician_trades" in [t.name for t in build_news_tools(on.yahoo, on)]
    tools = {t.name: t for t in build_fundamentals_tools(on.yahoo, on)}
    assert {
        "get_earnings_history",
        "get_reported_financials",
        "get_analyst_ratings",
    } <= set(tools)
    text = tools["get_earnings_history"].invoke(
        {"curr_date": "2026-12-01", "ticker": "AAPL", "trade_date": "2026-09-15"}
    )
    assert (
        "FY2026 Q4" not in text
    )  # the model's later date is clamped to the run's date
    # get_fundamentals falls back to Robinhood when Yahoo is down; a past date is withheld, not leaked
    assert "withheld" in tools["get_fundamentals"].invoke(
        {"curr_date": "2026-09-15", "ticker": "AAPL", "trade_date": "2026-09-15"}
    )
