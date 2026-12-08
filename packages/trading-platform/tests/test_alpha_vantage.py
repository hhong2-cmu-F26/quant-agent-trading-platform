"""Alpha Vantage request hardening.

Regressions for #990 (no request timeout -> can hang), #991 (invalid-key
responses mislabeled as rate limits and silently treated as transient), and
#1115 (fundamentals look-ahead filter never ran because the payload is a JSON
string, not a dict), and the date trim that keeps post-end_date bars out of a
historical run.
"""

import json

import pytest

import trading_platform_api.data.net as net
import trading_platform_api.data.vendors.alpha_vantage.common as av
import trading_platform_api.data.vendors.alpha_vantage.fundamentals as avf
import trading_platform_api.data.vendors.alpha_vantage.stock as avs


@pytest.fixture(autouse=True)
def _dummy_key(monkeypatch):
    monkeypatch.setenv("ALPHA_VANTAGE_API_KEY", "test-key")


class _FakeResponse:
    status_code = 200

    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        pass


def _patched_get(body, capture=None):
    def fake_get(url, params=None, **kwargs):
        if capture is not None:
            capture.update(kwargs)
        return _FakeResponse(body)

    return fake_get


@pytest.mark.unit
def test_request_passes_timeout(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        net.requests, "get", _patched_get("Date,Close\n2025-01-02,1.0", captured)
    )
    av._make_api_request("TIME_SERIES_DAILY", {"symbol": "AAPL"})
    assert captured.get("timeout") == av.REQUEST_TIMEOUT  # #990


@pytest.mark.unit
def test_rate_limit_detected(monkeypatch):
    body = '{"Information": "Our standard API rate limit is 25 requests per day. ... your API key ..."}'
    monkeypatch.setattr(net.requests, "get", _patched_get(body))
    with pytest.raises(av.AlphaVantageRateLimitError):
        av._make_api_request("TIME_SERIES_DAILY", {"symbol": "AAPL"})


@pytest.mark.unit
def test_invalid_key_not_mislabeled_as_rate_limit(monkeypatch):
    # AV's invalid-key notice mentions "API key"; it must NOT be treated as a
    # (transient) rate limit, but surface as a real configuration error (#991).
    body = (
        '{"Information": "the parameter apikey is invalid or missing. '
        'Please claim your free API key on (https://www.alphavantage.co/support/#api-key)."}'
    )
    monkeypatch.setattr(net.requests, "get", _patched_get(body))
    with pytest.raises(av.AlphaVantageNotConfiguredError):
        av._make_api_request("TIME_SERIES_DAILY", {"symbol": "AAPL"})
    with pytest.raises(
        av.AlphaVantageRateLimitError
    ):  # sanity: rate-limit path still distinct
        monkeypatch.setattr(
            net.requests,
            "get",
            _patched_get('{"Note": "API call frequency is 5 calls per minute."}'),
        )
        av._make_api_request("TIME_SERIES_DAILY", {"symbol": "AAPL"})


_FUNDAMENTALS_JSON = json.dumps(
    {
        "symbol": "AAPL",
        "annualReports": [
            {
                "fiscalDateEnding": "2025-12-31",
                "totalAssets": "1",
            },  # future -> must drop
            {
                "fiscalDateEnding": "2023-12-31",
                "totalAssets": "2",
            },  # past   -> must keep
        ],
        "quarterlyReports": [
            {
                "fiscalDateEnding": "2024-06-30",
                "totalAssets": "3",
            },  # future -> must drop
            {
                "fiscalDateEnding": "2023-09-30",
                "totalAssets": "4",
            },  # past   -> must keep
        ],
    }
)


@pytest.mark.unit
def test_fundamentals_no_curr_date_passes_through(monkeypatch):
    monkeypatch.setattr(avf, "_make_api_request", lambda fn, params: _FUNDAMENTALS_JSON)
    assert avf.get_income_statement("AAPL") == _FUNDAMENTALS_JSON


# ---------------------------------------------------------------------------
# Date trim (see the rationale on the unguarded trim in alpha_vantage.common)
# ---------------------------------------------------------------------------

_DAILY_CSV = (
    "timestamp,open,high,low,close,volume\n"
    "2024-05-13,1,1,1,1,10\n"  # after end_date -> must never be served
    "2024-05-10,1,1,1,1,10\n"
    "2024-05-09,1,1,1,1,10\n"
)


@pytest.mark.unit
def test_stock_data_is_trimmed_to_the_requested_window(monkeypatch):
    monkeypatch.setattr(avs, "_make_api_request", lambda *a, **k: _DAILY_CSV)
    out = avs.get_stock("IBM", "2024-05-09", "2024-05-10")
    assert "2024-05-10" in out and "2024-05-09" in out
    assert "2024-05-13" not in out, "bar after end_date leaked into the window"


@pytest.mark.unit
def test_unparseable_body_is_never_served_untrimmed(monkeypatch):
    """The trim used to swallow the failure and return the whole body, putting
    bars after end_date into a backtest. It must raise instead."""
    monkeypatch.setattr(
        avs, "_make_api_request", lambda *a, **k: "timestamp,close\nnot-a-date,1\n"
    )

    with pytest.raises(ValueError):
        avs.get_stock("IBM", "2024-05-09", "2024-05-10")


@pytest.mark.unit
def test_empty_body_still_passes_through(monkeypatch):
    monkeypatch.setattr(avs, "_make_api_request", lambda *a, **k: "")
    assert avs.get_stock("IBM", "2024-05-09", "2024-05-10") == ""


def test_request_error_message_carries_no_key(monkeypatch):
    # Alpha Vantage also sends its key in the URL (#1324).
    import requests

    key = "AVKEY1234567890XYZ"
    monkeypatch.setenv("ALPHA_VANTAGE_API_KEY", key)

    def boom(*a, **k):
        raise requests.Timeout(
            f"Read timed out. url: https://www.alphavantage.co/query?apikey={key}"
        )

    monkeypatch.setattr(net.requests, "get", boom)
    with pytest.raises(requests.Timeout) as caught:
        av._make_api_request("OVERVIEW", {"symbol": "IBM"})
    assert key not in str(caught.value)


@pytest.mark.unit
@pytest.mark.parametrize(
    "body",
    [
        '{"Note": "Thank you for using key k-secret. API call frequency is 5 calls per minute."}',
        '{"Information": "the apikey k-secret is invalid or missing."}',
    ],
)
def test_a_notice_echoing_the_key_never_carries_it(monkeypatch, body):
    """Alpha Vantage can echo the key in its notices; error text reaches logs."""
    monkeypatch.setenv("ALPHA_VANTAGE_API_KEY", "k-secret")
    monkeypatch.setattr(net.requests, "get", _patched_get(body))
    with pytest.raises(
        (av.AlphaVantageRateLimitError, av.AlphaVantageNotConfiguredError)
    ) as raised:
        av._make_api_request("TIME_SERIES_DAILY", {"symbol": "AAPL"})
    assert "k-secret" not in str(raised.value)


@pytest.mark.unit
def test_a_rejected_request_is_unavailable_not_data(monkeypatch):
    from trading_platform_api.data.errors import VendorUnavailableError

    monkeypatch.setenv("ALPHA_VANTAGE_API_KEY", "k-secret")
    body = '{"Error Message": "Invalid API call for apikey k-secret."}'
    monkeypatch.setattr(net.requests, "get", _patched_get(body))
    with pytest.raises(VendorUnavailableError) as raised:
        av._make_api_request("TIME_SERIES_DAILY", {"symbol": "NOPE"})
    assert "k-secret" not in str(raised.value)


@pytest.mark.unit
def test_the_news_window_includes_the_analysis_day(monkeypatch):
    """time_to was midnight at the start of the end date, so everything
    published during the analysis day, the most decision-relevant day, was
    excluded. The yfinance path includes it."""
    from trading_platform_api.data.vendors.alpha_vantage import (
        news as alpha_vantage_news,
    )

    seen = {}
    monkeypatch.setattr(
        alpha_vantage_news,
        "_make_api_request",
        lambda fn, params: seen.update(params) or "{}",
    )

    alpha_vantage_news.get_news("AAPL", "2026-03-10", "2026-03-14")

    assert seen["time_from"] == "20260310T0000"
    assert seen["time_to"] == "20260314T2359"


def test_ohlcv_vendor_parses_and_never_serves_past_end():
    from trading_platform_api.data.errors import NoMarketDataError
    from trading_platform_api.data.vendors.alpha_vantage import AlphaVantageOHLCVVendor

    csv = (
        "timestamp,open,high,low,close,adjusted_close,volume\n"
        "2024-01-05,10,11,9,10.5,10.5,100\n2024-01-04,9,10,8,9.5,9.5,200\n2024-01-03,8,9,7,,8.5,300\n"
    )
    bars = AlphaVantageOHLCVVendor(fetch=lambda s, a, b: csv).fetch_bars(
        "aapl", "2024-01-01", "2024-01-04"
    )
    assert [(b.timestamp.date().isoformat(), b.close) for b in bars] == [
        ("2024-01-04", 9.5)
    ]
    with pytest.raises(NoMarketDataError):
        AlphaVantageOHLCVVendor(fetch=lambda s, a, b: "").fetch_bars(
            "AAPL", "2024-01-01", "2024-01-04"
        )


def test_default_router_adds_alpha_vantage_only_with_a_key(monkeypatch):
    from trading_platform_api.data.router import default_ohlcv_router

    monkeypatch.setenv("TRADING_PLATFORM_OHLCV_VENDORS", "yfinance,alpha_vantage")
    monkeypatch.setenv("TRADING_PLATFORM_DISABLED_VENDORS", "")
    monkeypatch.delenv("ALPHA_VANTAGE_API_KEY", raising=False)
    assert [v.name for v in default_ohlcv_router().vendors] == [
        "yahoo"
    ]  # no key, no fallback
    monkeypatch.setenv("ALPHA_VANTAGE_API_KEY", "k")
    assert [v.name for v in default_ohlcv_router().vendors] == [
        "yahoo",
        "alpha_vantage",
    ]


@pytest.mark.parametrize(
    ("order", "disabled"),
    [
        ("yfinance,alpha_vantage,robinhood", "yfinance,alpha_vantage,robinhood"),
        ("alpha_vantage", ""),
    ],
)
def test_default_router_reports_an_empty_configured_chain(monkeypatch, order, disabled):
    from trading_platform_api.data.errors import VendorNotConfiguredError
    from trading_platform_api.data.router import default_ohlcv_router

    monkeypatch.setenv("TRADING_PLATFORM_OHLCV_VENDORS", order)
    monkeypatch.setenv("TRADING_PLATFORM_DISABLED_VENDORS", disabled)
    monkeypatch.delenv("ALPHA_VANTAGE_API_KEY", raising=False)
    with pytest.raises(VendorNotConfiguredError, match="no configured OHLCV vendor"):
        default_ohlcv_router()


def test_historical_news_reads_the_alpha_vantage_archive_first():
    from trading_platform_api.research.tools.research_tools import (
        DataSources,
        build_news_tools,
    )

    class Yahoo:
        def news(self, t, s, e):
            return "yahoo"

    class AV:
        @staticmethod
        def get_news(t, s, e):
            return "archive"

    sources = DataSources(yahoo=Yahoo(), alpha_vantage=AV())
    get_news = build_news_tools(sources.yahoo, sources)[0]
    assert (
        get_news.func(
            "2020-01-01", "2020-01-07", ticker="AAPL", trade_date="2020-01-07"
        )
        == "archive"
    )
    from trading_platform_api.data.date_window import market_today

    today = market_today()
    assert get_news.func(today, today, ticker="AAPL", trade_date=today) == "yahoo"
