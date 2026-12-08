from datetime import UTC, datetime, timedelta

import pytest

from test_research_graph import scripted_pair
from trading_platform_api.research.service import ResearchSetup
from trading_platform_api.ops.agent_os import AgentOS
from trading_platform_api.broker.gateway import MockRobinhoodGateway
from trading_platform_api.data.vendors.yahoo_research import YahooResearchVendor
from trading_platform_api.core.market_data import PriceBar
from trading_platform_api.core.models import Agent, AgentRole, AgentTask
from trading_platform_api.trading.orders import OrderWorkflow
from trading_platform_api.research.graph.build import ResearchGraphConfig
from trading_platform_api.research.llm.factory import LLMSettings
from trading_platform_api.research.service import ResearchService
from trading_platform_api.trading.risk import RiskEngine
from trading_platform_api.core.sqlite_store import SQLiteStore
from trading_platform_api.core.store import InMemoryStore
from trading_platform_api.ops.worker import build_default_worker


class _Ticker:
    info = {
        "longName": "Apple Inc.",
        "sector": "Technology",
        "industry": "Consumer Electronics",
    }

    def get_news(self, count):
        return []


def make_service(store, llms=None, **kw):
    start = datetime(2024, 6, 1, tzinfo=UTC)
    store.save_price_bars(
        [
            PriceBar(
                symbol="AAPL",
                timestamp=start + timedelta(days=i),
                open=100,
                high=101,
                low=99,
                close=100 + i * 0.1,
            )
            for i in range(220)
        ]
    )
    vendor = YahooResearchVendor(
        ticker_factory=lambda s: _Ticker(), search=lambda q, n: []
    )
    return ResearchService(
        store,
        ResearchSetup(
            llm_factory=lambda: llms or scripted_pair(),
            settings=LLMSettings(provider="scripted"),
            research_vendor=vendor,
            profile_lookup=lambda s: _Ticker.info,
            **kw,
        ),
    )


@pytest.mark.parametrize("store_kind", ["memory", "sqlite"])
def test_analyze_persists_completed_run_without_creating_orders(store_kind, tmp_path):
    store = (
        InMemoryStore() if store_kind == "memory" else SQLiteStore(tmp_path / "r.db")
    )
    run = make_service(store).analyze("aapl", trade_date="2025-01-02")

    saved = store.get_research_run(run.id)
    assert (
        saved.status == "completed"
        and saved.symbol == "AAPL"
        and saved.rating == "Overweight"
    )
    assert saved.portfolio_decision["rating"] == "Overweight"
    assert saved.trader_proposal["entry_price"] == 101.5
    assert set(saved.reports) == {
        "market_report",
        "sentiment_report",
        "news_report",
        "fundamentals_report",
    }
    assert "Mildly Bullish" in saved.reports["sentiment_report"]
    assert "Apple Inc." in saved.instrument_context
    assert "Bull Analyst" in saved.investment_debate
    assert store.list_proposals() == []
    events = [e["event_type"] for e in store.list_audit_events()]
    assert events[-3:] == [
        "research_run_started",
        "research_evidence_checked",
        "research_run_completed",
    ]


def test_failed_run_is_recorded_and_raised():
    class Boom:
        def with_structured_output(self, schema):
            raise RuntimeError("model down")

    from trading_platform_api.research.llm.factory import LLMPair

    store = InMemoryStore()
    service = make_service(
        store,
        llms=LLMPair(deep=Boom(), quick=Boom()),
        graph_config=ResearchGraphConfig(analysts=("market",)),
    )
    with pytest.raises(RuntimeError):
        service.analyze("AAPL", trade_date="2025-01-02")
    run = store.list_research_runs()[0]
    assert run.status == "failed" and "model down" in run.error


def test_bad_trade_date_is_rejected():
    with pytest.raises(ValueError):
        make_service(InMemoryStore()).analyze("AAPL", trade_date="01/02/2025")


def test_trade_date_is_stored_canonically():
    # Dates are compared as ISO strings downstream: "2025-1-2" never settles.
    run = make_service(InMemoryStore()).analyze("AAPL", trade_date="2025-1-2")
    assert run.trade_date == "2025-01-02"


def test_research_analyze_worker_task():
    store = InMemoryStore()
    service = make_service(store)
    worker = build_default_worker(
        store,
        OrderWorkflow(store, RiskEngine(), MockRobinhoodGateway()),
        research=service,
    )
    agent = AgentOS(store).register_agent(
        Agent(name="researcher", role=AgentRole.MARKET_RESEARCH)
    )
    AgentOS(store).create_task(
        AgentTask(
            agent_id=agent.id,
            kind="research.analyze",
            payload={
                "symbol": "AAPL",
                "trade_date": "2025-01-02",
                "analysts": ["market"],
            },
        )
    )
    assert worker.run_once().succeeded == 1
    result = store.list_tasks(status="completed")[0].result
    assert result["rating"] == "Overweight"
    assert store.get_research_run(result["research_run_id"]).analysts == ["market"]
    assert store.get_research_run(result["research_run_id"]).agent_id == agent.id
