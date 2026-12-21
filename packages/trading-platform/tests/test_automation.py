import asyncio
import json
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from trading_platform_api.assistants.triage.incidents import IncidentService
from trading_platform_api.broker.gateway import MockRobinhoodGateway
from trading_platform_api.core.auth import ApiTokenMiddleware
from trading_platform_api.core.models import (
    AutomationState,
    Incident,
    NotificationState,
    ResearchRun,
    utc_now,
)
from trading_platform_api.core.sqlite_store import SQLiteStore
from trading_platform_api.ops import automation as auto, notifications
from trading_platform_api.ops.scheduler import Scheduler
from trading_platform_api.ops.worker import AgentTaskWorker
from trading_platform_api.trading.orders import OrderWorkflow
from trading_platform_api.trading.risk import RiskEngine


@pytest.fixture
def flow(tmp_path, monkeypatch):
    path = tmp_path / "mandate.json"
    path.write_text(
        json.dumps(
            dict(
                max_daily_loss=100,
                max_drawdown=0.05,
                max_trades_per_day=2,
                max_total_exposure=1000,
                allowed_instruments=["equity"],
                universe=dict(min_price=1, min_average_daily_dollar_volume=0),
            )
        )
    )
    monkeypatch.setenv("TRADING_PLATFORM_MANDATE_PATH", str(path))
    monkeypatch.delenv("TRADING_PLATFORM_ALLOW_AUTO_SUBMIT", raising=False)
    return OrderWorkflow(
        SQLiteStore(tmp_path / "db"), RiskEngine(), MockRobinhoodGateway()
    )


def arm(flow):
    flow.store.save_automation(AutomationState(level="auto"))
    flow.store.audit("automation_equity", equity=100000)


def test_level_api(flow, monkeypatch):
    from trading_platform_api.api import ops

    monkeypatch.setattr(ops.wiring, "repository", flow.store)
    monkeypatch.setattr(ops.wiring, "order_workflow", flow)
    app = FastAPI()
    app.add_middleware(ApiTokenMiddleware, token="secret", broker_mode="mock")
    app.include_router(ops.router)
    client = TestClient(app)
    path = "/automation/level"
    body = {"level": "auto", "approved_by": "reviewer"}
    assert client.post(path, json=body).status_code == 401
    client.headers["authorization"] = "Bearer secret"
    assert client.get("/automation").json()["level"] == "manual"
    assert client.post(path, json={"level": "propose"}).status_code == 409
    assert client.post(path, json=body).json()["level"] == "auto"
    assert flow.store.list_audit_events()[-1]["payload"]["approved_by"] == "reviewer"
    assert client.post(path, json={"level": "manual"}).json()["level"] == "manual"
    flow.store.audit("live_safety_checked", passed=False)
    assert client.post(path, json=body).status_code == 409
    assert "live_safety" in client.get("/automation/breakers").json()["active"]
    flow.store.audit("live_safety_checked", passed=True)
    flow.broker.broker_name = "robinhood_mcp"
    assert client.post(path, json=body).status_code == 409


@pytest.mark.parametrize(
    "flag,level", [("true", "propose"), ("false", "propose"), ("typo", "manual")]
)
def test_one_time_migration(flow, monkeypatch, flag, level):
    key = "TRADING_PLATFORM_ALLOW_AUTO_SUBMIT"
    monkeypatch.setenv(key, flag)
    assert auto.current(flow.store).level == level
    monkeypatch.setenv(key, "false" if level == "manual" else "")
    assert auto.current(SQLiteStore(flow.store.path)).level == level


def test_schedule_and_backlog(flow, monkeypatch):
    store = flow.store
    now = datetime(2025, 3, 4, 10, tzinfo=auto.NY)
    monkeypatch.setattr("trading_platform_api.ops.worker.utc_now", lambda: now)
    scheduler = Scheduler(store)
    assert scheduler.tick(now) == []
    store.save_automation(AutomationState(level="propose"))
    jobs = scheduler.tick(now)
    assert jobs and all(t.payload["schedule_job"] != "execute" for t in jobs)
    arm(flow)
    (execute,) = scheduler.tick(now)
    assert execute.payload["schedule_job"] == "execute"
    auto.trip(store, "unknown_orders")
    worker = AgentTaskWorker(store)
    for job in [*jobs, execute]:
        worker.register(job.kind, lambda task: {"ran": True})
    worker.run_once()
    assert store.get_task(execute.id).result == {"skipped": "automation level"}
    assert all(store.get_task(job.id).result == {"ran": True} for job in jobs)


def test_losses_stick_and_notify_once(flow):
    arm(flow)
    flow.broker.account.equity = 94000
    asyncio.run(auto.sample(flow))
    state = auto.current(flow.store)
    assert state.level == "propose" and state.breakers == ["daily_loss", "drawdown"]
    flow.broker.account.equity = 100000
    asyncio.run(auto.sample(flow))
    auto.trip(flow.store, "incident")
    assert auto.current(flow.store) == state
    lines = notifications._events(flow.store, NotificationState(), utc_now())
    assert len(lines) == 1 and "daily_loss" in lines[0]


def test_consecutive_cycles(flow):
    arm(flow)
    for error in [True, False, True]:
        flow.store.audit("pipeline_cycle_completed", had_error=error)
    auto.evaluate(flow)
    assert auto.current(flow.store).level == "auto"
    flow.store.audit("pipeline_cycle_completed", had_error=True)
    auto.evaluate(flow)
    assert auto.current(flow.store).breakers == ["failing_runs"]


def test_quality_at_twenty_points(flow):
    arm(flow)
    now = utc_now()
    for i in range(20):
        flow.store.save_research_run(
            ResearchRun(
                symbol="X",
                trade_date="2025-03-04",
                status="completed",
                provider="live",
                created_at=now - timedelta(minutes=i),
                evidence_gate={"passed": i >= 4},
            )
        )
    auto.evaluate(flow)
    assert auto.current(flow.store).breakers == ["reasoning_quality"]


def test_incident_blocks_reentry(flow):
    arm(flow)
    IncidentService(flow.store, auto_diagnose=False).open(
        Incident(
            kind="on_demand", severity="high", fingerprint="a", title="investigate"
        )
    )
    assert auto.current(flow.store).breakers == ["incident"]
    assert "incident" in auto.active(flow)


def test_restart_in_session(flow):
    arm(flow)
    auto.restart(flow.store, datetime(2025, 11, 28, 13, tzinfo=auto.NY))
    assert auto.current(flow.store).level == "auto"
    auto.restart(flow.store, datetime(2025, 11, 28, 12, tzinfo=auto.NY))
    assert auto.current(flow.store).breakers == ["liveness"]


def test_missing_mandate(flow):
    arm(flow)
    flow.mandate.path.write_text("{}")
    auto.evaluate(flow)
    assert auto.current(flow.store).breakers == ["mandate"]


def test_weekend_window_and_prior_mark(flow):
    now = datetime(2025, 3, 29, 12, tzinfo=auto.NY)

    def mark(days, value):
        return {
            "event_type": "automation_equity",
            "created_at": (now - timedelta(days=days)).isoformat(),
            "payload": {"equity": value},
        }

    policy = flow.mandate.policy
    assert auto.losses(
        [mark(26, 12000), mark(1, 10000), mark(0, 10000)], now, policy
    ) == ["drawdown"]
    assert auto.losses([mark(50, 12000), mark(0, 10000)], now, policy) == ["daily_loss"]


def test_live_scheduler_rejects_persisted_auto(flow, monkeypatch):
    arm(flow)
    monkeypatch.setenv("TRADING_PLATFORM_BROKER_GATEWAY", "robinhood_mcp")
    jobs = Scheduler(flow.store).tick(datetime(2025, 3, 4, 10, tzinfo=auto.NY))
    assert jobs and all(j.payload["schedule_job"] != "execute" for j in jobs)
    assert auto.current(flow.store).level == "propose"


def test_worker_checks_actual_broker_before_execute(flow, monkeypatch):
    from trading_platform_api.ops.worker import build_default_worker

    arm(flow)
    now = datetime(2025, 3, 4, 10, tzinfo=auto.NY)
    monkeypatch.setattr("trading_platform_api.ops.worker.utc_now", lambda: now)
    jobs = Scheduler(flow.store).tick(now)
    execute = next(j for j in jobs if j.payload["schedule_job"] == "execute")
    worker = build_default_worker(flow.store, flow)
    flow.broker.broker_name = "robinhood_mcp"
    execute.started_at = now
    assert worker._dispatch(execute, lambda task: {"ran": True}) == {
        "skipped": "automation level"
    }
    assert auto.current(flow.store).breakers == ["mandate"]


def test_failed_sample_visible_until_recovery(flow):
    arm(flow)
    flow.broker.account.equity = 0
    assert not asyncio.run(auto.sample(flow))
    assert "equity_unavailable" in auto.active(flow)
    flow.broker.account.equity = 100000
    assert asyncio.run(auto.sample(flow))
    assert not auto.active(flow)
    assert auto.current(flow.store).level == "propose"


def test_transition_rolls_back_on_audit_error(flow, monkeypatch):
    store = flow.store
    assert auto.current(store).level == "manual"

    def fail(*args):
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(store, "_write_audit", fail)
    with pytest.raises(RuntimeError, match="audit unavailable"):
        store.transition_automation(
            AutomationState(level="auto"), "automation_level_changed", "test"
        )
    assert auto.current(SQLiteStore(store.path)).level == "manual"


def test_memory_transition_drops_event_on_write_error(monkeypatch):
    from trading_platform_api.core.store import InMemoryStore

    store = InMemoryStore()
    arm_state = AutomationState(level="auto")
    store.save_automation(arm_state)

    def fail(state):
        raise RuntimeError("write failed")

    monkeypatch.setattr(store, "save_automation", fail)
    with pytest.raises(RuntimeError, match="write failed"):
        auto.trip(store, "incident")
    assert not store.list_audit_events()
    assert auto.current(store) == arm_state


def test_daily_overview_and_schedule(flow):
    from trading_platform_api.ops.loop import overview, upcoming
    from trading_platform_api.ops.daily_review import DailyReviewService

    arm(flow)
    auto.trip(flow.store, "drawdown")
    state = overview(flow)
    assert state["trips"] == [["drawdown"]]
    assert state["limits"]["max_daily_loss"] == 100
    assert (
        DailyReviewService(flow.store).generate().risk_summary["loop"]["trips"]
        == state["trips"]
    )
    now = datetime(2025, 3, 4, 9, 34, tzinfo=auto.NY)
    assert upcoming(now, "auto")[0]["name"] == "execute"
    assert upcoming(now, "propose")[0]["at"] == "Tue 09:45"
    assert not upcoming(now, "manual")
