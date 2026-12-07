from datetime import UTC, datetime, timedelta

from trading_platform_api.data.ingestion import BarIngestionService
from trading_platform_api.data.router import OHLCVRouter
from trading_platform_api.core.market_data import PriceBar
from trading_platform_api.research.tools.market_tools import MarketDataToolkit
from trading_platform_api.core.store import InMemoryStore


def _seed(store, symbol="AAPL", days=300, start=datetime(2024, 6, 1, tzinfo=UTC)):
    store.save_price_bars(
        [
            PriceBar(
                symbol=symbol,
                timestamp=start + timedelta(days=i),
                open=100 + i * 0.1,
                high=101 + i * 0.1,
                low=99 + i * 0.1,
                close=100 + i * 0.1,
                volume=1_000 + i,
            )
            for i in range(days)
        ]
    )


def test_stock_data_is_point_in_time():
    store = InMemoryStore()
    _seed(store)
    toolkit = MarketDataToolkit(store)
    out = toolkit.stock_data("AAPL", "2025-01-01", "2025-01-10")
    assert "2025-01-10" in out and "2025-01-11" not in out
    get_stock_data = toolkit.as_tools()[0]
    clamped = get_stock_data.func(
        "2025-01-01", "2025-03-01", symbol="AAPL", trade_date="2025-01-05"
    )
    assert "2025-01-05" in clamped and "2025-01-06" not in clamped


def test_indicators_and_snapshot():
    store = InMemoryStore()
    _seed(store)
    toolkit = MarketDataToolkit(store)
    rsi = toolkit.indicators(
        "AAPL", "rsi, close_50_sma", "2025-03-01", look_back_days=5
    )
    assert (
        "## rsi values" in rsi
        and "## close_50_sma values" in rsi
        and "2025-03-01:" in rsi
    )
    assert "Unsupported" in toolkit.indicators("AAPL", "magic", "2025-03-01")
    snap = toolkit.snapshot("AAPL", "2025-03-01")
    assert "Latest trading row used: 2025-03-01" in snap and "| rsi |" in snap


def test_market_frame_adjusts_for_known_splits_without_rebasing_stored_prices():
    store = InMemoryStore()
    before = datetime(2025, 1, 2, tzinfo=UTC)
    split_day = datetime(2025, 1, 3, tzinfo=UTC)
    store.save_price_bars(
        [
            PriceBar(
                symbol="AAPL",
                timestamp=before,
                open=100,
                high=100,
                low=100,
                close=100,
                volume=1_000,
                price_basis="as_traded",
            ),
            PriceBar(
                symbol="AAPL",
                timestamp=split_day,
                open=50,
                high=50,
                low=50,
                close=50,
                volume=2_000,
                price_basis="as_traded",
                split_ratio=2,
            ),
        ]
    )
    toolkit = MarketDataToolkit(store)
    assert list(toolkit.frame("AAPL", "2025-01-02", "2025-01-03")["Close"]) == [50, 50]
    assert list(toolkit.frame("AAPL", "2025-01-02", "2025-01-02")["Close"]) == [100]
    assert [b.close for b in store.list_price_bars("AAPL")] == [100, 50]
    store.save_price_bars(
        [
            PriceBar(
                symbol="AAPL",
                timestamp=split_day,
                open=51,
                high=51,
                low=51,
                close=51,
                volume=2_000,
                price_basis="as_traded",
            ),
        ]
    )
    assert list(toolkit.frame("AAPL", "2025-01-02", "2025-01-03")["Close"]) == [50, 51]


def test_missing_data_is_reported_not_invented():
    toolkit = MarketDataToolkit(InMemoryStore())
    assert "unavailable" in toolkit.stock_data("ZZZ", "2025-01-01", "2025-01-10")


class _Vendor:
    name = "fake"

    def __init__(self):
        self.calls = 0

    def fetch_bars(self, symbol, start, end):
        self.calls += 1
        first = datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=UTC)
        days = (datetime.strptime(end, "%Y-%m-%d").replace(tzinfo=UTC) - first).days + 1
        return [
            PriceBar(
                symbol=symbol,
                timestamp=first + timedelta(days=i),
                open=1,
                high=2,
                low=0.5,
                close=1.5,
            )
            for i in range(days)
        ]


def test_auto_fetch_fills_store_once():
    store = InMemoryStore()
    vendor = _Vendor()
    toolkit = MarketDataToolkit(
        store, BarIngestionService(store, OHLCVRouter([vendor]))
    )
    assert "2025-01-10" in toolkit.stock_data("MSFT", "2025-01-01", "2025-01-10")
    toolkit.stock_data("MSFT", "2025-01-02", "2025-01-09")
    assert vendor.calls == 1
