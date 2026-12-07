from datetime import UTC, datetime, timedelta

import pytest

from trading_platform_api.core.market_data import PriceBar
from trading_platform_api.core.sqlite_store import SQLiteStore
from trading_platform_api.core.store import InMemoryStore


def _bars(symbol="AAPL", days=5):
    start = datetime(2025, 3, 3, tzinfo=UTC)
    return [
        PriceBar(
            symbol=symbol,
            timestamp=start + timedelta(days=i),
            open=10 + i,
            high=11 + i,
            low=9 + i,
            close=10 + i,
        )
        for i in range(days)
    ]


@pytest.fixture(params=["memory", "sqlite"])
def repo(request, tmp_path):
    return (
        InMemoryStore() if request.param == "memory" else SQLiteStore(tmp_path / "t.db")
    )


def test_list_price_bars_never_returns_bars_after_as_of(repo):
    repo.save_price_bars(_bars())
    cutoff = datetime(2025, 3, 5, tzinfo=UTC)
    bars = repo.list_price_bars("aapl", as_of=cutoff)
    assert [b.timestamp.day for b in bars] == [3, 4, 5]
    assert len(repo.list_price_bars("AAPL")) == 5


def test_as_of_limit_keeps_the_latest_bars_before_cutoff(repo):
    repo.save_price_bars(_bars())
    bars = repo.list_price_bars("AAPL", limit=2, as_of=datetime(2025, 3, 6))
    assert [b.timestamp.day for b in bars] == [5, 6]
