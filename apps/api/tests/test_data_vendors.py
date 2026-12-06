import pandas as pd
import pytest

from trading_platform_api.data.errors import NoMarketDataError, VendorUnavailableError
from trading_platform_api.data.router import OHLCVRouter
from trading_platform_api.data.vendors.yahoo import YahooOHLCVVendor


def _frame(days, closes, tz="America/New_York"):
    index = pd.DatetimeIndex(pd.to_datetime(days)).tz_localize(tz)
    index.name = "Date"
    return pd.DataFrame(
        {"Open": closes, "High": [c + 1 for c in closes], "Low": [c - 1 for c in closes],
         "Close": closes, "Volume": [1000] * len(closes)},
        index=index,
    )


def test_yahoo_vendor_converts_rows_and_never_returns_bars_after_end():
    calls = []

    def history(canonical, start, end_exclusive):
        calls.append((canonical, start, end_exclusive))
        return _frame(["2025-03-03", "2025-03-04", "2025-03-05"], [10.0, 11.0, 12.0])

    bars = YahooOHLCVVendor(history).fetch_bars("aapl", "2025-03-01", "2025-03-04")

    assert calls == [("AAPL", "2025-03-01", "2025-03-05")]
    assert [b.close for b in bars] == [10.0, 11.0]
    assert bars[-1].timestamp.date().isoformat() == "2025-03-04"
    assert bars[0].symbol == "AAPL"


def test_yahoo_vendor_drops_unsettled_rows_and_rejects_stale_frames():
    frame = _frame(["2025-01-02", "2025-01-03"], [10.0, 11.0])
    frame.loc[frame.index[-1], "Close"] = float("nan")
    bars = YahooOHLCVVendor(lambda *_: frame).fetch_bars("MSFT", "2025-01-01", "2025-01-03")
    assert len(bars) == 1

    with pytest.raises(NoMarketDataError, match="stale"):
        YahooOHLCVVendor(lambda *_: frame).fetch_bars("MSFT", "2025-01-01", "2025-03-01")


def test_yahoo_vendor_empty_answer_is_no_data():
    with pytest.raises(NoMarketDataError):
        YahooOHLCVVendor(lambda *_: None).fetch_bars("ZZZZ", "2025-01-01", "2025-01-10")


class _Vendor:
    def __init__(self, name, result):
        self.name, self.result = name, result

    def fetch_bars(self, symbol, start, end):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def test_router_skips_unavailable_vendor_and_reports_which_served():
    bars = YahooOHLCVVendor(lambda *_: _frame(["2025-03-03"], [10.0])).fetch_bars("A", "2025-03-01", "2025-03-03")
    router = OHLCVRouter([_Vendor("down", VendorUnavailableError("503")), _Vendor("up", bars)])
    assert router.fetch_bars("A", "2025-03-01", "2025-03-03") == (bars, "up")


def test_router_distinguishes_absence_from_outage():
    with pytest.raises(NoMarketDataError):
        OHLCVRouter([_Vendor("a", NoMarketDataError("X"))]).fetch_bars("X", "2025-01-01", "2025-01-02")
    with pytest.raises(VendorUnavailableError):
        OHLCVRouter([
            _Vendor("a", NoMarketDataError("X")), _Vendor("b", VendorUnavailableError("timeout")),
        ]).fetch_bars("X", "2025-01-01", "2025-01-02")


@pytest.mark.integration
def test_yahoo_live_fetch():
    bars = YahooOHLCVVendor().fetch_bars("SPY", "2025-01-02", "2025-01-31")
    assert len(bars) > 15
