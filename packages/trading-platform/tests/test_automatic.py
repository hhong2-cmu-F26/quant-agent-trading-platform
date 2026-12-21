import asyncio
import json
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from trading_platform_api.broker.paper_broker import PaperGateway
from trading_platform_api.core.auth import ApiTokenMiddleware
from trading_platform_api.core.market_data import PriceBar
from trading_platform_api.core.models import (
    Agent,
    AgentRole,
    AutomationState,
    WorkerHeartbeat,
    PaperPermission,
    OrderProposalCreate,
    ResearchRun,
    CreditTierState,
    utc_now,
)
from trading_platform_api.core.sqlite_store import SQLiteStore
from trading_platform_api.ops.cycle import PipelineService
from trading_platform_api.trading import automatic
from trading_platform_api.trading.orders import OrderWorkflow
from trading_platform_api.trading.order_sync import BrokerOrderSyncService
from trading_platform_api.trading.risk import RiskEngine


def today():
    return utc_now().astimezone(automatic.NY).date().isoformat()


def bar(day):
    return PriceBar(
        symbol="AAPL",
        timestamp=day,
        open=100,
        high=101,
        low=99,
        close=100,
        volume=100000,
    )


@pytest.fixture
def flow(tmp_path, monkeypatch):
    monkeypatch.setattr(automatic, "_in_session", lambda now: True)
    path = tmp_path / "mandate.json"
    path.write_text(
        json.dumps(
            dict(
                max_daily_loss=100,
                max_drawdown=0.05,
                max_trades_per_day=5,
                max_total_exposure=5000,
                max_auto_order_notional=300,
                max_auto_daily_notional=350,
                allowed_instruments=["equity"],
                universe=dict(min_price=1, min_average_daily_dollar_volume=0),
            )
        )
    )
    monkeypatch.setenv("TRADING_PLATFORM_MANDATE_PATH", str(path))
    store = SQLiteStore(tmp_path / "store.db")
    store.save_worker_heartbeat(
        WorkerHeartbeat(
            instance_id="worker", heartbeat_at=utc_now(), stale_after_seconds=300
        )
    )
    store.save_automation(AutomationState(level="auto", approved_by="user"))
    store.save_paper_permission(
        PaperPermission(mode="paper", approved_by="user", auto_approve=True)
    )
    store.add_agent(Agent(id="pm", name="pm", role=AgentRole.EXECUTION))
    store.save_price_bars(
        [bar(datetime.fromisoformat(today() + "T12:00:00+00:00") - timedelta(days=1))]
    )
    from trading_platform_api.core.models import AccountState

    store.save_account_state(AccountState(cash=10000, buying_power=10000, equity=10000))
    store.audit("portfolio_synced", equity=10000)
    broker = PaperGateway(
        store, tmp_path / "paper.json", starting_cash=10000, today=today
    )
    return OrderWorkflow(store, RiskEngine(), broker)


def plan(wf, qty=2, side="buy", price=100):
    run = ResearchRun(
        symbol="AAPL",
        agent_id="pm",
        trade_date=today(),
        status="completed",
        broker_mode="paper",
        evidence_gate={"passed": True},
    )
    wf.store.save_research_run(run)
    request = OrderProposalCreate(
        symbol="AAPL",
        agent_id="pm",
        strategy_id="llm_multi_agent_v1",
        quantity=qty,
        side=side,
        limit_price=price,
        protection_plan={"max_loss_pct": 5},
    )
    pid, _ = wf.record_research_plan(run.id, request, "test")
    PipelineService(wf, None, None)._review(pid)
    return wf.store.get_proposal(pid)


def submit(wf):
    return asyncio.run(automatic.submit_approved(wf))


def test_paper_fill_and_exits(flow):
    order = plan(flow)
    assert order.execution_policy.checks["approved_by"] == "automation"
    with pytest.raises(ValueError, match="worker"):
        asyncio.run(flow.submit(order.id))
    assert submit(flow)["submitted"] == [order.id]
    assert not submit(flow)["submitted"]
    flow.store.save_price_bars(
        [bar(datetime.fromisoformat(today() + "T12:00:00+00:00"))]
    )
    asyncio.run(BrokerOrderSyncService(flow.store, flow.broker).sync_submitted())
    filled = flow.store.get_proposal(order.id)
    assert filled.status == "filled"
    assert filled.protective_order.broker_order_id


def test_notional_limits_and_manual_reapproval(flow):
    assert plan(flow, 4).status == "broker_reviewed"
    first, second = plan(flow), plan(flow)
    result = submit(flow)
    assert result == {"submitted": [first.id], "held": {second.id: "daily_limit"}}
    held = flow.store.get_proposal(second.id)
    assert held.status == "approved_for_execution" and not held.dispatch_reserved_at
    flow.approve_for_execution(second.id, approved_by="operator")
    assert not submit(flow)["submitted"]
    asyncio.run(flow.submit(second.id))


@pytest.mark.parametrize("tier", ["watch", "probation"])
def test_credit_demotion_after_review(flow, tier):
    order = plan(flow)
    key = order.execution_policy.checks["credit_key"]
    flow.store.save_credit_tier(CreditTierState(key=key, tier=tier))
    assert submit(flow)["held"][order.id] == "credit"
    assert not asyncio.run(flow.broker.account_orders())


def test_permission_revoked_during_broker_reads(flow, monkeypatch):
    order = plan(flow)

    async def revoke():
        flow.store.save_paper_permission(PaperPermission())
        return []

    monkeypatch.setattr(flow.broker, "account_orders", revoke)
    assert submit(flow)["held"][order.id] == "permission"
    assert not flow.store.get_proposal(order.id).dispatch_reserved_at


def test_stale_or_unprotected(flow):
    order = plan(flow)
    order.broker_reviewed_at -= timedelta(hours=2)
    flow.store.save_proposal(order)
    assert submit(flow)["held"][order.id] == "reviews"
    assert plan(flow, 1.5).status == "broker_reviewed"


def test_session_hours():
    stamp = datetime(2025, 11, 28, 9, 35, tzinfo=automatic.NY)
    assert automatic._in_session(stamp)
    assert not automatic._in_session(stamp - timedelta(minutes=1))
    assert not automatic._in_session(stamp.replace(hour=13))
    assert not automatic._in_session(stamp + timedelta(days=1))


def test_registry_api(flow, monkeypatch):
    from trading_platform_api.api import ops

    flow.store.save_paper_permission(PaperPermission())
    monkeypatch.setattr(ops.wiring, "repository", flow.store)
    monkeypatch.setattr(ops.wiring, "order_workflow", flow)
    app = FastAPI()
    app.add_middleware(ApiTokenMiddleware, token="secret", broker_mode="paper")
    app.include_router(ops.router)
    client = TestClient(app)
    path = "/strategies/registry/llm_multi_agent_v1/mode"
    body = {"mode": "paper", "auto_approve": True}
    assert client.post(path, json=body).status_code == 401
    client.headers["authorization"] = "Bearer secret"
    assert client.post(path, json=body).status_code == 409
    assert (
        client.post(path, json={**body, "approved_by": "operator"}).status_code == 200
    )
    assert client.get("/strategies/registry").json()[0]["auto_approve"]
    assert client.post(path, json={"mode": "live"}).status_code == 422
    assert client.post(path, json={"mode": "off"}).status_code == 200
    with pytest.raises(ValueError, match="not enabled"):
        plan(flow)


def test_manual_takeover_does_not_demote_or_skip_next_order(flow, monkeypatch):
    first, second = plan(flow), plan(flow)
    review = flow.broker.review_equity_order

    async def takeover(order):
        if order.id == first.id:
            flow.approve_for_execution(first.id, approved_by="operator")
        return await review(order)

    monkeypatch.setattr(flow.broker, "review_equity_order", takeover)
    assert submit(flow) == {
        "submitted": [second.id],
        "held": {first.id: "approval_changed"},
    }
    assert flow.store.automation_state().level == "auto"
    assert not flow.store.get_proposal(first.id).execution


def test_unknown_dispatch_retains_reservation_and_demotes(flow, monkeypatch):
    order = plan(flow)

    async def unknown(proposal):
        raise TimeoutError

    monkeypatch.setattr(flow.broker, "_place_equity_order", unknown)
    assert submit(flow)["held"][order.id] == "dispatch"
    assert flow.store.automation_state().breakers == ["dispatch"]
    saved = flow.store.get_proposal(order.id)
    assert saved.dispatch_reserved_at and saved.automatic_notional == 200
    assert not submit(flow)["submitted"]


def test_live_worker_never_dispatches_a_paper_approval(flow):
    order = plan(flow)
    flow.broker.broker_name = "robinhood_mcp"
    assert not submit(flow)["submitted"]
    with pytest.raises(ValueError):
        asyncio.run(flow.submit(order.id))
    with pytest.raises(ValueError):
        flow.approve_for_execution(order.id, approved_by="operator")
    assert not asyncio.run(flow.broker.account_orders())


def test_demotion_at_gateway_releases_capacity(flow, monkeypatch):
    order = plan(flow)
    place = flow.broker.place_equity_order

    async def demote(proposal):
        flow.store.save_automation(AutomationState(level="propose"))
        return await place(proposal)

    monkeypatch.setattr(flow.broker, "place_equity_order", demote)
    assert submit(flow)["held"][order.id] == "permission"
    saved = flow.store.get_proposal(order.id)
    assert not saved.dispatch_reserved_at and saved.automatic_notional is None
    assert not asyncio.run(flow.broker.account_orders())


def test_exits_first(flow):
    first = plan(flow, 1)
    assert submit(flow)["submitted"] == [first.id]
    flow.store.save_price_bars(
        [bar(datetime.fromisoformat(today() + "T12:00:00+00:00"))]
    )
    asyncio.run(BrokerOrderSyncService(flow.store, flow.broker).sync_submitted())
    buy = plan(flow, 2)
    sell = plan(flow, 1, "sell")
    assert submit(flow) == {"submitted": [sell.id], "held": {buy.id: "daily_limit"}}


def test_review_timeout_is_not_an_uncertain_dispatch(flow, monkeypatch):
    first, second = plan(flow), plan(flow)
    review = flow.broker.review_equity_order

    async def timeout(order):
        if order.id == first.id:
            raise TimeoutError
        return await review(order)

    monkeypatch.setattr(flow.broker, "review_equity_order", timeout)
    assert submit(flow) == {"held": {first.id: "preflight"}, "submitted": [second.id]}
    assert flow.store.automation_state().level == "auto"


def test_exact_dollar_limits(flow):
    path = flow.mandate.path
    limits = json.loads(path.read_text())
    limits.update(max_auto_order_notional=99.60, max_auto_daily_notional=199.20)
    path.write_text(json.dumps(limits))
    wf = OrderWorkflow(flow.store, RiskEngine(), flow.broker)
    first, second = plan(wf, 3, price=33.20), plan(wf, 3, price=33.20)
    assert submit(wf)["submitted"] == [first.id, second.id]
