from datetime import UTC, datetime, timedelta

import pytest

from trading_platform_api.ops.agent_os import AgentOS
from trading_platform_api.broker.gateway import MockRobinhoodGateway
from trading_platform_api.data.errors import NoMarketDataError, VendorUnavailableError
from trading_platform_api.data.ingestion import BarIngestionService
from trading_platform_api.data.router import OHLCVRouter
from trading_platform_api.core.market_data import PriceBar
from trading_platform_api.core.models import Agent, AgentRole, AgentTask
from trading_platform_api.trading.orders import OrderWorkflow
from trading_platform_api.trading.risk import RiskEngine
from trading_platform_api.core.sqlite_store import SQLiteStore
from trading_platform_api.core.store import InMemoryStore
from trading_platform_api.ops.worker import build_default_worker


class FakeVendor:
    name = "fake"

    def __init__(self, failures=None):
        self.failures = failures or {}
        self.calls = []

    def fetch_bars(self, symbol, start, end):
        self.calls.append((symbol, start, end))
        if symbol in self.failures:
            raise self.failures[symbol]
        first = datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=UTC)
        last = datetime.strptime(end, "%Y-%m-%d").replace(tzinfo=UTC)
        bars, day, i = [], first, 0
        while day <= last:
            bars.append(
                PriceBar(
                    symbol=symbol,
                    timestamp=day,
                    open=100 + i,
                    high=101 + i,
                    low=99 + i,
                    close=100 + i,
                )
            )
            day += timedelta(days=1)
            i += 1
        return bars


def test_ingest_saves_bars_runs_quality_check_and_audits():
    store = InMemoryStore()
    vendor = FakeVendor()
    service = BarIngestionService(store, OHLCVRouter([vendor]))

    result = service.ingest(["aapl"], start="2025-03-01", end="2025-03-10")

    assert result["succeeded"] == 1
    entry = result["results"][0]
    assert (
        entry["symbol"] == "AAPL"
        and entry["ingested"] == 10
        and entry["source"] == "fake"
    )
    assert entry["quality"]["passed"] is True
    assert len(store.list_price_bars("AAPL")) == 10
    assert store.list_audit_events()[-1]["event_type"] == "market_data_ingested"


def test_ingest_reports_per_symbol_failures_without_stopping():
    store = InMemoryStore()
    vendor = FakeVendor(
        {"BAD": NoMarketDataError("BAD"), "DOWN": VendorUnavailableError("timeout")}
    )
    result = BarIngestionService(store, OHLCVRouter([vendor])).ingest(
        ["BAD", "DOWN", "MSFT"],
        start="2025-03-01",
        end="2025-03-03",
    )
    assert (result["succeeded"], result["failed"]) == (1, 2)
    types = {r["symbol"]: r.get("error_type") for r in result["results"]}
    assert types == {
        "BAD": "NoMarketDataError",
        "DOWN": "VendorUnavailableError",
        "MSFT": None,
    }
    assert [e["event_type"] for e in store.list_audit_events()].count(
        "market_data_ingest_failed"
    ) == 2


def test_ingest_defaults_to_lookback_window_and_validates_input():
    vendor = FakeVendor()
    service = BarIngestionService(InMemoryStore(), OHLCVRouter([vendor]))
    service.ingest(["SPY"], end="2025-03-10", lookback_days=5)
    assert vendor.calls == [("SPY", "2025-03-05", "2025-03-10")]
    with pytest.raises(ValueError):
        service.ingest([], end="2025-03-10")
    with pytest.raises(ValueError):
        service.ingest(["SPY"], start="2025-03-11", end="2025-03-10")


@pytest.mark.parametrize("persistent", [False, True])
def test_ingest_backfills_legacy_prices_before_switching_basis(tmp_path, persistent):
    store = SQLiteStore(tmp_path / "platform.db") if persistent else InMemoryStore()
    old_day = datetime(2025, 3, 3, tzinfo=UTC)
    store.save_price_bars(
        [PriceBar(symbol="AAPL", timestamp=old_day, open=49, high=51, low=48, close=50)]
    )

    class ReportedVendor(FakeVendor):
        def fetch_bars(self, symbol, start, end):
            bars = super().fetch_bars(symbol, start, end)
            return [
                bar.model_copy(update={"price_basis": "as_traded"})
                for bar in bars
                if self.complete or bar.timestamp != old_day
            ]

    vendor = ReportedVendor()
    service = BarIngestionService(store, OHLCVRouter([vendor]))
    vendor.complete = False
    assert service.ingest(["AAPL"], start="2025-03-04", end="2025-03-04")["failed"] == 1
    assert [(bar.close, bar.price_basis) for bar in store.list_price_bars("AAPL")] == [
        (50, None)
    ]

    vendor.complete = True
    assert (
        service.ingest(["AAPL"], start="2025-03-04", end="2025-03-04")["succeeded"] == 1
    )
    assert [(bar.close, bar.price_basis) for bar in store.list_price_bars("AAPL")] == [
        (100, "as_traded"),
        (100, "as_traded"),
    ]
    legacy_update = PriceBar(
        symbol="AAPL", timestamp=old_day, open=49, high=51, low=48, close=50
    )
    with pytest.raises(ValueError, match="mix price bases"):
        store.save_price_bars([legacy_update])
    assert [bar.close for bar in store.list_price_bars("AAPL")] == [100, 100]


def test_worker_ingest_bars_task_then_momentum_task_reads_stored_bars():
    store = InMemoryStore()
    workflow = OrderWorkflow(store, RiskEngine(), MockRobinhoodGateway())
    worker = build_default_worker(
        store, workflow, BarIngestionService(store, OHLCVRouter([FakeVendor()]))
    )
    agent = AgentOS(store).register_agent(
        Agent(name="data", role=AgentRole.QUANT_RESEARCH)
    )
    AgentOS(store).create_task(
        AgentTask(
            agent_id=agent.id,
            kind="market_data.ingest_bars",
            payload={"symbols": ["AAPL"], "start": "2025-01-01", "end": "2025-02-15"},
        )
    )
    assert worker.run_once().succeeded == 1

    AgentOS(store).create_task(
        AgentTask(
            agent_id=agent.id,
            kind="quant.momentum_proposal",
            payload={"symbol": "AAPL", "as_of": "2025-02-15T00:00:00+00:00"},
        )
    )
    summary = worker.run_once()
    assert summary.succeeded == 1
    task = store.list_tasks(status="completed", limit=10)
    momentum = next(t for t in task if t.kind == "quant.momentum_proposal")
    assert momentum.result["features"]["timestamp"].startswith("2025-02-15")
