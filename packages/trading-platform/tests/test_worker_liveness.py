from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from trading_platform_api.core.models import AgentTask, OrderProposal, ExecutionReceipt
from trading_platform_api.core.sqlite_store import SQLiteStore
from trading_platform_api.core.store import InMemoryStore
from trading_platform_api.ops import liveness
from trading_platform_api.ops.daily_review import DailyReviewService
from trading_platform_api.ops.worker import AgentTaskWorker
from trading_platform_api.ops.worker_service import (
    WorkerService,
    WorkerServiceConfig,
    build_worker_from_repository,
)


def once(worker):
    return WorkerService(worker, WorkerServiceConfig(max_iterations=1)).run()


def queue(store, kind):
    return store.add_task(AgentTask(agent_id="scheduler", kind=kind))


def test_heartbeat_on_every_poll_and_stale_reporting(tmp_path, monkeypatch):
    from trading_platform_api.api import wiring
    from trading_platform_api.main import app

    store = SQLiteStore(tmp_path / "book.db")
    now = datetime(2026, 1, 5, 15, tzinfo=UTC)
    monkeypatch.setattr(liveness, "utc_now", lambda: now)
    monkeypatch.setenv("TRADING_PLATFORM_WORKER_STALE_SECONDS", "10")
    assert liveness.worker_status(store)["state"] == "never_seen"
    worker = AgentTaskWorker(store)
    stamps = []

    def tick():
        nonlocal now
        stamps.append(store.get_worker_heartbeat().heartbeat_at)
        now += timedelta(seconds=2)

    from types import SimpleNamespace

    WorkerService(
        worker,
        WorkerServiceConfig(max_iterations=3, idle_sleep=False),
        SimpleNamespace(tick=tick),
    ).run()
    assert len(set(stamps)) == 3
    reader = SQLiteStore(store.path)
    monkeypatch.setattr(wiring, "repository", reader)
    client = TestClient(app)
    assert client.get("/worker/liveness").json()["state"] == "healthy"
    now += timedelta(seconds=10)
    stale = client.get("/worker/liveness").json()
    assert stale["state"] == "stale"
    assert stale["reconciliation_required"]
    report = DailyReviewService(reader).generate()
    assert report.risk_summary["worker_liveness"]["cycles_blocked"]
    assert any("Worker stale" in a for a in report.anomalies)


def test_restart_reconciles_before_queued_cycle_even_after_fast_restart(tmp_path):
    store = SQLiteStore(tmp_path / "book.db")
    once(AgentTaskWorker(store))
    worker = AgentTaskWorker(SQLiteStore(store.path))
    events = []

    def recover():
        assert liveness.worker_status(store)["cycles_blocked"]
        events.append("sync")
        return {"skipped": [], "checked": 0}

    worker.reconcile_on_restart = recover
    worker.register("pipeline.run_cycle", lambda task: events.append("cycle") or {})
    queue(store, "pipeline.run_cycle")
    assert once(worker).succeeded == 1
    assert events == ["sync", "cycle"]
    assert liveness.worker_status(store)["last_reconciled_at"]


def test_failure_does_not_starve_other_work_or_let_api_bypass_gate(monkeypatch):
    store = InMemoryStore()
    once(AgentTaskWorker(store))
    worker = AgentTaskWorker(store)
    cycle = queue(store, "pipeline.run_cycle")
    queue(store, "triage.scan")
    worker.register("pipeline.run_cycle", lambda task: {})
    worker.register("triage.scan", lambda task: {})

    def fail():
        raise RuntimeError("secret broker detail")

    worker.reconcile_on_restart = fail
    assert once(worker).succeeded == 1
    assert worker.run_once().processed == 0
    assert store.get_task(cycle.id).status == "pending"
    status = liveness.worker_status(store)
    assert status["recovery_error"] == "RuntimeError" and "secret" not in str(status)
    worker.reconcile_on_restart = lambda: {"skipped": [], "checked": 0}
    assert once(worker).succeeded == 1
    assert not liveness.worker_status(store)["cycles_blocked"]


def test_real_recovery_has_no_fifty_order_cutoff_and_blocks_skips(monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_BROKER_GATEWAY", "mock")
    store = InMemoryStore()
    for i in range(52):
        store.add_proposal(
            OrderProposal(
                agent_id="a",
                symbol="X",
                side="buy",
                quantity=1,
                order_type="limit",
                status="submitted",
                execution=ExecutionReceipt(broker_order_id=f"id{i}", status="submitted")
                if i
                else None,
            )
        )
    worker = build_worker_from_repository(store)
    cycle = queue(store, "pipeline.run_cycle")
    once(worker)
    assert len(store.list_broker_orders(limit=None)) == 51
    assert store.get_task(cycle.id).status == "pending"
    assert liveness.worker_status(store)["state"] == "recovering"


def test_stale_gap_requires_successful_recovery_with_backoff(monkeypatch):
    store = InMemoryStore()
    clock = liveness.WorkerLiveness(store)
    now = datetime(2026, 1, 1, tzinfo=UTC)
    elapsed = 100
    monkeypatch.setattr(liveness, "utc_now", lambda: now)
    monkeypatch.setattr(liveness.time, "monotonic", lambda: elapsed)
    calls = []

    def reconcile():
        calls.append(elapsed)
        if len(calls) == 1:
            raise TimeoutError
        return {"skipped": [], "checked": 0}

    clock.poll(reconcile)
    assert not calls
    now += timedelta(seconds=clock.timeout)
    clock.poll(reconcile)
    assert liveness.worker_status(store)["cycles_blocked"]
    elapsed += 29
    clock.poll(reconcile)
    assert calls == [100]
    elapsed += 1
    clock.poll(reconcile)
    assert calls == [100, 130]
    assert liveness.worker_status(store)["state"] == "healthy"


def test_ambiguous_dispatch_requires_operator_reconciliation():
    store = InMemoryStore()
    store.add_proposal(
        OrderProposal(
            agent_id="a",
            symbol="X",
            side="buy",
            quantity=1,
            order_type="limit",
            status="approved_for_execution",
            dispatch_reserved_at=datetime.now(UTC),
        )
    )
    clock = liveness.WorkerLiveness(store)
    clock.poll(lambda: {"checked": 0, "skipped": []})
    assert liveness.worker_status(store)["cycles_blocked"]


def test_api_cannot_start_cycle_before_upgrade_recovery(monkeypatch):
    from trading_platform_api.api import wiring
    from trading_platform_api.main import app

    store = InMemoryStore()
    store.add_proposal(
        OrderProposal(
            agent_id="a",
            symbol="X",
            side="buy",
            quantity=1,
            order_type="limit",
            status="submitted",
            execution=ExecutionReceipt(broker_order_id="one", status="submitted"),
        )
    )
    cycle = queue(store, "pipeline.run_cycle")
    worker = AgentTaskWorker(store)
    worker.register("pipeline.run_cycle", lambda task: {})
    monkeypatch.setattr(wiring, "task_worker", worker)
    monkeypatch.setattr(wiring, "repository", store)
    client = TestClient(app)
    assert client.get("/worker/liveness").json()["cycles_blocked"]
    assert client.post("/worker/run-once").json()["processed"] == 0
    assert store.get_task(cycle.id).status == "pending"
    assert store.get_worker_heartbeat() is None
