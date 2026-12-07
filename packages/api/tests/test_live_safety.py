import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

API_DIR = Path(__file__).resolve().parents[1]
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from trading_platform_api.broker.gateway import MockRobinhoodGateway
from trading_platform_api.trading.live_safety import LiveSafetyConfig, LiveSafetyService
from trading_platform_api.core.market_data import PriceBar
from trading_platform_api.core.models import AccountState, PortfolioPosition
from trading_platform_api.core.store import InMemoryStore


def test_live_safety_passes_when_state_matches_broker():
    store = InMemoryStore()
    now = datetime.now(timezone.utc)
    store.save_account_state(
        AccountState(buying_power=10_000, cash=10_000, equity=10_000)
    )
    store.save_position(PortfolioPosition(symbol="AAPL", quantity=2, average_price=100))
    store.save_price_bars(
        [
            PriceBar(
                symbol="AAPL",
                timestamp=now,
                open=100,
                high=101,
                low=99,
                close=100,
                volume=1_000_000,
            )
        ]
    )
    broker = MockRobinhoodGateway(
        positions=[PortfolioPosition(symbol="AAPL", quantity=2, average_price=100)]
    )

    report = asyncio.run(LiveSafetyService(store, broker).check())

    assert report.passed is True
    assert report.issue_count == 0
    assert store.list_audit_events()[0]["event_type"] == "live_safety_checked"


def test_live_safety_flags_missing_account_stale_data_and_position_mismatch():
    store = InMemoryStore()
    stale = datetime.now(timezone.utc) - timedelta(days=3)
    store.save_position(PortfolioPosition(symbol="AAPL", quantity=2, average_price=100))
    store.save_price_bars(
        [
            PriceBar(
                symbol="AAPL",
                timestamp=stale,
                open=100,
                high=101,
                low=99,
                close=100,
                volume=1_000_000,
            )
        ]
    )
    broker = MockRobinhoodGateway(
        positions=[PortfolioPosition(symbol="AAPL", quantity=1, average_price=100)]
    )

    report = asyncio.run(
        LiveSafetyService(
            store,
            broker,
            LiveSafetyConfig(max_market_data_age_seconds=60),
        ).check()
    )

    codes = {issue.code for issue in report.issues}
    assert report.passed is False
    assert "missing_account_state" in codes
    assert "stale_market_data" in codes
    assert "position_mismatch" in codes
