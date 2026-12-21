from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier

import pytest

from trading_platform_api.ops.agent_os import AgentOS
from trading_platform_api.broker.gateway import MockRobinhoodGateway
from trading_platform_api.core.market_data import PriceBar
from trading_platform_api.core.models import (
    AccountState,
    Agent,
    AgentRole,
    AgentTask,
    PortfolioPosition,
    ResearchRun,
)
from trading_platform_api.trading.orders import OrderWorkflow
from trading_platform_api.research.bridge.service import ResearchBridgeService
from trading_platform_api.trading.risk import RiskEngine
from trading_platform_api.core.sqlite_store import SQLiteStore
from trading_platform_api.core.store import InMemoryStore
from trading_platform_api.ops.worker import build_default_worker


def setup(rating="Buy", trade_date="2025-01-02", store=None):
    store = store if store is not None else InMemoryStore()
    agent = AgentOS(store).register_agent(
        Agent(name="pm", role=AgentRole.MARKET_RESEARCH)
    )
    store.save_price_bars(
        [
            PriceBar(
                symbol="AAPL",
                timestamp=datetime(2025, 1, 1, tzinfo=UTC) + timedelta(days=i),
                open=1,
                high=1,
                low=1,
                close=100.0 + i,
            )
            for i in range(5)
        ]
    )
    run = store.save_research_run(
        ResearchRun(
            symbol="AAPL",
            trade_date=trade_date,
            status="completed",
            rating=rating,
            agent_id=agent.id,
            portfolio_decision={"rating": rating, "executive_summary": "go"},
        )
    )
    workflow = OrderWorkflow(store, RiskEngine(), MockRobinhoodGateway())
    return store, agent, run, workflow, ResearchBridgeService(workflow)


def test_historical_run_sizes_off_stored_close_and_links_proposal():
    store, agent, run, _, service = setup()
    result = service.propose(run.id)
    assert (
        result["action"] == "buy"
        and result["price_source"] == "stored_close_2025-01-02"
    )
    proposal = store.get_proposal(result["proposal_id"])
    assert (
        proposal.limit_price == round(101.0 * 1.002, 2)
        and proposal.strategy_id == "llm_multi_agent_v1"
    )
    assert store.get_research_run(run.id).proposal_id == proposal.id
    assert service.propose(run.id)["action"] == "existing"
    assert len(store.list_proposals()) == 1


def test_sell_without_position_creates_nothing_but_records_outcome():
    store, _, run, _, service = setup(rating="Sell")
    result = service.propose(run.id)
    assert result["proposal_id"] is None and "long-only" in result["reason"]
    assert store.get_research_run(run.id).bridge_outcome == result["reason"]
    assert store.list_audit_events()[-1]["event_type"] == "research_bridge_planned"


def test_sell_with_synced_position():
    store, _, run, _, service = setup(rating="Sell")
    store.save_position(PortfolioPosition(symbol="AAPL", quantity=4, average_price=90))
    store.save_account_state(AccountState(buying_power=0, cash=0, equity=400))
    assert (
        service.propose(run.id)["proposal_id"] is None
    )  # synced shares belong to manual


def test_todays_run_prefers_broker_quote():
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    store, _, run, _, service = setup(trade_date=today)
    price, source = service.reference_price("AAPL", today)
    assert source.startswith("broker_") and price > 0


def test_unknown_run_rejected():
    _, _, _, _, service = setup()
    with pytest.raises(ValueError):
        service.propose("research_missing")


def test_research_propose_worker_task():
    store, agent, run, workflow, _ = setup()
    worker = build_default_worker(store, workflow)
    AgentOS(store).create_task(
        AgentTask(
            agent_id=agent.id,
            kind="research.propose",
            payload={"research_run_id": run.id},
        )
    )
    assert worker.run_once().succeeded == 1
    assert store.list_tasks(status="completed")[0].result["action"] == "buy"


def test_bridge_proposal_passes_the_existing_gates():
    import asyncio

    from trading_platform_api.trading.execution_policy import (
        ExecutionPolicy,
        ExecutionPolicyConfig,
    )

    store, _, run, _, _ = setup()
    workflow = OrderWorkflow(
        store,
        RiskEngine(),
        MockRobinhoodGateway(),
        ExecutionPolicy(ExecutionPolicyConfig(allow_auto_submit=False)),
    )
    store.save_account_state(asyncio.run(workflow.broker.get_account()))
    proposal_id = ResearchBridgeService(workflow).propose(run.id)["proposal_id"]
    assert workflow.risk_review(proposal_id).risk.approved
    assert workflow.protection_review(proposal_id).protection.approved
    asyncio.run(workflow.broker_review(proposal_id))
    with pytest.raises(ValueError, match="manual execution approval required"):
        workflow.approve_for_execution(proposal_id)


@pytest.mark.parametrize("use_sqlite", [False, True])
def test_concurrent_bridge_requests_share_one_proposal(
    monkeypatch, tmp_path, use_sqlite
):
    path = tmp_path / "shared.db"
    repository = SQLiteStore(path) if use_sqlite else InMemoryStore()
    store, _, run, _, first_service = setup(store=repository)
    second_store = SQLiteStore(path) if use_sqlite else store
    second_service = ResearchBridgeService(
        OrderWorkflow(second_store, RiskEngine(), MockRobinhoodGateway())
    )
    barrier = Barrier(2, timeout=5)

    def reference_price(symbol, trade_date):
        barrier.wait()
        return 101.0, "test"

    services = (first_service, second_service)
    for service in services:
        monkeypatch.setattr(service, "reference_price", reference_price)
    with ThreadPoolExecutor(2) as threads:
        results = list(threads.map(lambda service: service.propose(run.id), services))

    assert {result["action"] for result in results} == {"buy", "existing"}
    assert len(store.list_proposals()) == 1
    assert {result["proposal_id"] for result in results} == {
        store.get_research_run(run.id).proposal_id
    }
    assert (
        sum(
            event["event_type"] == "order_proposed"
            for event in store.list_audit_events()
        )
        == 1
    )


def test_bridge_transaction_rolls_back_proposal_if_run_update_fails(
    monkeypatch, tmp_path
):
    store, _, run, _, service = setup(store=SQLiteStore(tmp_path / "rollback.db"))
    write_object = store._write_object

    def reject_run_write(conn, kind, object_id, model):
        if kind == "research_run":
            raise RuntimeError("run write failed")
        return write_object(conn, kind, object_id, model)

    with monkeypatch.context() as patch:
        patch.setattr(store, "_write_object", reject_run_write)
        with pytest.raises(RuntimeError, match="run write failed"):
            service.propose(run.id)

    assert store.list_proposals() == []
    assert store.get_research_run(run.id).proposal_id is None
    proposal_id = service.propose(run.id)["proposal_id"]
    assert store.get_research_run(run.id).proposal_id == proposal_id
    assert store.get_proposal(proposal_id) is not None
