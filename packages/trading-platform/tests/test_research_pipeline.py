from datetime import UTC, datetime, timedelta

import pytest

from test_research_graph import scripted_pair
from trading_platform_api.research.service import ResearchSetup
from trading_platform_api.ops.agent_os import AgentOS
from trading_platform_api.broker.gateway import MockRobinhoodGateway
from trading_platform_api.data.ingestion import BarIngestionService
from trading_platform_api.data.router import OHLCVRouter
from trading_platform_api.data.vendors.yahoo_research import YahooResearchVendor
from trading_platform_api.trading.execution_policy import (
    ExecutionPolicy,
    ExecutionPolicyConfig,
)
from trading_platform_api.core.market_data import PriceBar
from trading_platform_api.core.models import AccountState, Agent, AgentRole, AgentTask
from trading_platform_api.trading.orders import OrderWorkflow
from trading_platform_api.research.graph.build import ResearchGraphConfig
from trading_platform_api.research.llm.factory import LLMSettings
from trading_platform_api.ops.cycle import PipelineService
from trading_platform_api.research.service import ResearchService
from trading_platform_api.trading.risk import PortfolioRiskEngine
from trading_platform_api.core.store import InMemoryStore
from trading_platform_api.ops.worker import build_default_worker


class DailyVendor:
    name = "fake"

    def fetch_bars(self, symbol, start, end):
        first = datetime.strptime(start, "%Y-%m-%d").replace(tzinfo=UTC)
        last = datetime.strptime(end, "%Y-%m-%d").replace(tzinfo=UTC)
        out, day, i = [], first, 0
        while day <= last:
            out.append(
                PriceBar(
                    symbol=symbol,
                    timestamp=day,
                    open=100,
                    high=101,
                    low=99,
                    close=100 + i * 0.01,
                )
            )
            day += timedelta(days=1)
            i += 1
        return out


class _Ticker:
    info = {"longName": "Co"}

    def get_news(self, count):
        return []


def build(auto_submit=False, equity=10_000):
    store = InMemoryStore()
    broker = MockRobinhoodGateway(
        account=AccountState(buying_power=equity, cash=equity, equity=equity)
    )
    workflow = OrderWorkflow(
        store,
        PortfolioRiskEngine(store),
        broker,
        ExecutionPolicy(ExecutionPolicyConfig(allow_auto_submit=auto_submit)),
    )
    ingestion = BarIngestionService(store, OHLCVRouter([DailyVendor()]))
    research = ResearchService(
        store,
        ResearchSetup(
            llm_factory=scripted_pair,
            settings=LLMSettings(provider="scripted"),
            ingestion=ingestion,
            profile_lookup=lambda s: _Ticker.info,
            research_vendor=YahooResearchVendor(
                ticker_factory=lambda s: _Ticker(), search=lambda q, n: []
            ),
            graph_config=ResearchGraphConfig(analysts=("market",)),
        ),
    )
    agent = AgentOS(store).register_agent(
        Agent(name="pipeline", role=AgentRole.EXECUTION)
    )
    return store, workflow, ingestion, research, agent


def today():
    return datetime.now(UTC).strftime("%Y-%m-%d")


def test_cycle_goes_from_no_data_to_reviewed_proposal_and_never_submits():
    store, workflow, ingestion, research, agent = build()
    summary = PipelineService(workflow, research, ingestion).run_cycle(
        ["aapl"], agent.id, trade_date=today()
    )

    assert summary["aborted"] is None
    assert summary["steps"]["live_safety"]["passed"]
    result = summary["results"][0]
    assert result["rating"] == "Overweight" and result["action"] == "buy"
    assert result["gates"]["stopped_at"] == "policy"  # manual approval required
    proposal = store.get_proposal(result["proposal_id"])
    assert proposal.status == "broker_reviewed" and proposal.execution is None
    assert len(store.list_price_bars("SPY")) > 0


def test_cycle_with_auto_policy_stops_at_approved_for_execution():
    store, workflow, ingestion, research, agent = build(auto_submit=True)
    summary = PipelineService(workflow, research, ingestion).run_cycle(
        ["AAPL"], agent.id, trade_date=today()
    )
    proposal = store.get_proposal(summary["results"][0]["proposal_id"])
    assert proposal.status == "approved_for_execution" and proposal.execution is None


@pytest.mark.parametrize("stage", ["proposal planning", "proposal review"])
def test_cycle_reconciles_after_one_symbols_proposal_fails(monkeypatch, stage):
    store, workflow, ingestion, research, agent = build()
    service = PipelineService(workflow, research, ingestion)
    if stage == "proposal planning":
        propose = service.bridge.propose

        def fail_aapl_plan(run_id, agent_id, **kwargs):
            if store.get_research_run(run_id).symbol == "AAPL":
                raise TimeoutError("bridge unavailable")
            return propose(run_id, agent_id, **kwargs)

        monkeypatch.setattr(service.bridge, "propose", fail_aapl_plan)
    else:
        review = workflow.broker.review_equity_order

        async def fail_aapl_review(proposal):
            if proposal.symbol == "AAPL":
                raise TimeoutError("broker unavailable")
            return await review(proposal)

        monkeypatch.setattr(workflow.broker, "review_equity_order", fail_aapl_review)

    summary = service.run_cycle(["AAPL", "MSFT"], agent.id, trade_date=today())
    aapl, msft = summary["results"]
    assert aapl["research_run_id"] and aapl["error"].startswith(
        f"{stage} failed: TimeoutError"
    )
    if stage == "proposal review":
        assert store.get_proposal(aapl["proposal_id"]).execution is None
    assert msft["gates"]["stopped_at"] == "policy"
    assert summary["steps"]["reconcile"]["ok"]


def test_cycle_aborts_when_safety_fails():
    store, workflow, ingestion, research, agent = build(equity=0)
    summary = PipelineService(workflow, research, ingestion).run_cycle(
        ["AAPL"], agent.id, trade_date=today()
    )
    assert summary["aborted"] == "live safety check failed"
    assert "non_positive_equity" in summary["steps"]["live_safety"]["issues"]
    assert store.list_research_runs() == []


def test_watchlist_validation():
    store, workflow, ingestion, research, agent = build()
    service = PipelineService(workflow, research, ingestion)
    with pytest.raises(ValueError):
        service.run_cycle([], agent.id)
    with pytest.raises(ValueError):
        service.run_cycle([f"S{i}" for i in range(11)], agent.id)


def test_pipeline_worker_task():
    store, workflow, ingestion, research, agent = build()
    worker = build_default_worker(store, workflow, ingestion, research)
    AgentOS(store).create_task(
        AgentTask(
            agent_id=agent.id,
            kind="pipeline.run_cycle",
            payload={"watchlist": ["AAPL"], "trade_date": today()},
        )
    )
    assert worker.run_once().succeeded == 1
    assert (
        store.list_tasks(status="completed")[0].result["results"][0]["action"] == "buy"
    )
