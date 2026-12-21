from datetime import datetime, time

from trading_platform_api.core.models import AutomationState
from trading_platform_api.ops.scheduler import NEW_YORK, ScheduleConfig, Scheduler
from trading_platform_api.core.store import InMemoryStore
from trading_platform_api.ops.worker import AgentTaskWorker
from trading_platform_api.ops.worker_service import WorkerService, WorkerServiceConfig


def at(day, hh, mm):
    return datetime(2025, 3, day, hh, mm, tzinfo=NEW_YORK)  # 2025-03-03 is a Monday


def make(watchlist=("AAPL", "MSFT")):
    store = InMemoryStore()
    store.save_automation(AutomationState(level="auto"))
    return store, Scheduler(
        store, ScheduleConfig(watchlist=watchlist, analysts=("market",))
    )


def test_jobs_queue_once_after_their_time():
    store, scheduler = make()
    assert scheduler.tick(at(3, 8, 29)) == []
    prepare = scheduler.tick(at(3, 8, 30))
    assert [t.kind for t in prepare] == [
        "credit.review_tiers",
        "worker.liveness",
        "live.safety_check",
        "market_data.quality_check",
        "market_data.quality_check",
        "broker.decline_stale_approvals",
    ]
    assert [t.payload["symbol"] for t in prepare[3:5]] == ["AAPL", "MSFT"]
    assert [t.kind for t in scheduler.tick(at(3, 8, 59))] == ["discovery.run"]
    first = scheduler.tick(at(3, 9, 1))
    assert [t.kind for t in first] == ["pipeline.run_cycle"]
    assert first[0].payload == {
        "discovery": True,
        "analysts": ["market"],
        "schedule_job": "pre_open_cycle",
        "schedule_until": "2025-03-03T16:00:00",
        "schedule_date": "2025-03-03",
        "trade_date": "2025-03-03",
    }
    assert [t.kind for t in scheduler.tick(at(3, 9, 35))] == [
        "execution.submit_approved"
    ]
    assert scheduler.tick(at(3, 9, 44)) == []
    assert [t.kind for t in scheduler.tick(at(3, 9, 45))] == [
        "broker.sync_orders",
        "broker.audit_agent_orders",
        "triage.scan",
    ]
    assert scheduler.tick(at(3, 9, 59)) == []
    assert len(scheduler.tick(at(3, 12, 0))) == 3
    assert scheduler.tick(at(3, 12, 1)) == []
    assert sorted(t.kind for t in scheduler.tick(at(3, 17, 0))) == [
        "broker.realized_results",
        "daily_review.generate",
        "market_data.ingest_bars",
        "market_data.ingest_fundamentals",
        "market_data.ingest_news",
        "market_data.ingest_relations",
        "research.settle_decisions",
    ]
    assert scheduler.tick(at(3, 18, 0)) == []
    assert "pipeline.run_cycle" in {t.kind for t in scheduler.tick(at(4, 15, 0))}
    assert len(scheduler.tick(at(4, 17, 0))) == 7


def test_a_pre_open_cycle_is_skipped_after_the_close():
    store, scheduler = make()
    queued = scheduler.tick(at(3, 17, 0))  # the worker first ticks after the close
    assert "pipeline.run_cycle" not in {t.kind for t in queued}
    assert len(queued) == 8
    assert scheduler.tick(at(3, 18, 0)) == []
    skipped = [
        e
        for e in store.list_audit_events()
        if e["event_type"] == "schedule_job_skipped"
    ]
    assert [(e["payload"]["job"], e["payload"]["date"]) for e in skipped] == [
        ("pre_open_cycle", "2025-03-03")
    ]


def test_weekend_and_empty_watchlist():
    store, scheduler = make()
    assert [t.kind for t in scheduler.tick(at(8, 10, 0))] == ["retro.weekly"]
    assert scheduler.tick(at(8, 11, 0)) == []
    assert scheduler.tick(at(9, 12, 0)) == []
    store, scheduler = make(watchlist=())
    assert [t.kind for t in scheduler.tick(at(4, 9, 30))] == [
        "worker.liveness",
        "live.safety_check",
        "discovery.run",
        "pipeline.run_cycle",
    ]


def test_scheduler_reuses_its_agent():
    store, scheduler = make()
    scheduler.tick(at(3, 9, 30))
    scheduler.tick(at(4, 9, 30))
    assert [a.name for a in store.list_agents()] == ["scheduler"]


def test_config_from_env(monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_WATCHLIST", "aapl, msft,")
    monkeypatch.setenv("TRADING_PLATFORM_PRE_OPEN_TIME", "08:45")
    config = ScheduleConfig.from_env()
    assert config.watchlist == ("AAPL", "MSFT") and config.pre_open == time(8, 45)


def test_worker_service_ticks_scheduler():
    store, scheduler = make()
    calls = []
    scheduler.tick = lambda now=None: calls.append(now)
    WorkerService(
        AgentTaskWorker(store),
        WorkerServiceConfig(max_iterations=2, idle_sleep=False),
        scheduler=scheduler,
    ).run()
    assert len(calls) == 2


def test_nyse_holidays_follow_the_exchange_rules():
    from datetime import date

    from trading_platform_api.data.market_calendar import is_trading_day, nyse_holidays

    assert nyse_holidays(2025) == {
        date(2025, 1, 1),
        date(2025, 1, 20),
        date(2025, 2, 17),
        date(2025, 4, 18),
        date(2025, 5, 26),
        date(2025, 6, 19),
        date(2025, 7, 4),
        date(2025, 9, 1),
        date(2025, 11, 27),
        date(2025, 12, 25),
    }
    # 2022: New Year's on a Saturday closes nothing; Christmas on Sunday closes Monday the 26th.
    assert date(2021, 12, 31) not in nyse_holidays(2021) and date(
        2022, 12, 26
    ) in nyse_holidays(2022)
    # 2026: Independence Day on a Saturday closes Friday the 3rd.
    assert date(2026, 7, 3) in nyse_holidays(2026) and date(
        2026, 4, 3
    ) in nyse_holidays(2026)
    assert date(2021, 6, 18) not in nyse_holidays(2021)  # Juneteenth only from 2022
    assert not is_trading_day(date(2025, 3, 8)) and is_trading_day(date(2025, 3, 7))


def test_scheduler_skips_holidays_and_extra_closures(monkeypatch):
    store = InMemoryStore()
    store.save_automation(AutomationState(level="auto"))
    scheduler = Scheduler(store, ScheduleConfig(watchlist=("AAPL",)))
    good_friday = datetime(2025, 4, 18, 17, 0, tzinfo=NEW_YORK)
    assert scheduler.tick(good_friday) == []
    monkeypatch.setenv("TRADING_PLATFORM_MARKET_CLOSED_DATES", "2025-01-09")
    assert scheduler.tick(datetime(2025, 1, 9, 17, 0, tzinfo=NEW_YORK)) == []
    assert len(scheduler.tick(datetime(2025, 1, 10, 17, 0, tzinfo=NEW_YORK))) == 7


def test_tick_command_queues_due_jobs_once(monkeypatch, tmp_path, capsys):
    from trading_platform_api.ops import scheduler as scheduler_module
    from trading_platform_api.ops import worker_service
    from trading_platform_api.core.sqlite_store import SQLiteStore

    monkeypatch.setenv("TRADING_PLATFORM_DB_PATH", str(tmp_path / "tick.db"))
    monkeypatch.setenv("TRADING_PLATFORM_WATCHLIST", "AAPL")
    monkeypatch.setenv("TRADING_PLATFORM_ALLOW_AUTO_SUBMIT", "false")
    real_tick = scheduler_module.Scheduler.tick
    monkeypatch.setattr(
        scheduler_module.Scheduler,
        "tick",
        lambda self, now=None: real_tick(self, at(3, 17, 0)),
    )

    assert worker_service.main(["--tick"]) == 0
    assert "queued=8" in capsys.readouterr().out  # after the close: no pre-open cycle
    assert worker_service.main(["--tick"]) == 0
    assert "queued=0" in capsys.readouterr().out
    assert (
        len(SQLiteStore(tmp_path / "tick.db").list_tasks(status="pending", limit=100))
        == 8
    )


def test_half_day_and_first_session_after_holiday():
    store, scheduler = make()

    def tick(month, day, hh, mm):
        return scheduler.tick(datetime(2025, month, day, hh, mm, tzinfo=NEW_YORK))

    assert tick(9, 1, 10, 0) == []
    assert "credit.review_tiers" in {t.kind for t in tick(9, 2, 8, 30)}
    assert "credit.review_tiers" not in {t.kind for t in tick(9, 3, 8, 30)}
    assert "broker.sync_orders" in {t.kind for t in tick(11, 28, 13, 0)}
    assert tick(11, 28, 13, 15) == []
    settle = tick(11, 28, 13, 30)
    assert [t.kind for t in settle[-3:]] == [
        "broker.realized_results",
        "research.settle_decisions",
        "daily_review.generate",
    ]
    assert (
        settle[-3].payload["end"] == settle[-1].payload["report_date"] == "2025-11-28"
    )


def test_concurrent_ticks_do_not_reset_tasks(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from trading_platform_api.core.sqlite_store import SQLiteStore

    store = SQLiteStore(tmp_path / "worker.db")
    store.save_automation(AutomationState(level="auto"))
    config = ScheduleConfig(watchlist=("AAPL", "AAPL"))
    with ThreadPoolExecutor(2) as pool:
        batches = list(
            pool.map(lambda _: Scheduler(store, config).tick(at(4, 10, 0)), range(2))
        )
    assert len(store.list_agents()) == 1
    tasks = [t for batch in batches for t in batch]
    assert len(tasks) == len({t.payload["schedule_job"] for t in tasks}) == 10
    tasks[0].status = "completed"
    store.save_task(tasks[0])
    assert Scheduler(store, config).tick(at(4, 10, 1)) == []
    assert store.get_task(tasks[0].id).status == "completed"


def test_expired_jobs_do_not_run_from_backlog(monkeypatch):
    store, scheduler = make()
    jobs = scheduler.tick(at(4, 10, 0))
    worker = AgentTaskWorker(store)
    for task in jobs:
        worker.register(task.kind, lambda task: {"ran": True})
    monkeypatch.setattr("trading_platform_api.ops.worker.utc_now", lambda: at(4, 17, 0))
    assert worker.run_once(limit=len(jobs)).failed == 0
    assert all(
        store.get_task(t.id).result == {"skipped": "expired in queue"} for t in jobs
    )


def test_decision_cutoff_tracks_half_day():
    from types import SimpleNamespace
    from trading_platform_api.research.memory.decisions import read_after_close

    run = SimpleNamespace(
        trade_date="2025-11-28",
        completed_at=datetime(2025, 11, 28, 14, tzinfo=NEW_YORK),
    )
    assert read_after_close(run)


def test_explicit_regular_settlement_time_on_half_day(monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_POST_CLOSE_TIME", "16:30")
    store = InMemoryStore()
    store.save_automation(AutomationState(level="propose"))
    scheduler = Scheduler(store)
    half_day = datetime(2025, 11, 28, 13, 30, tzinfo=NEW_YORK)
    assert scheduler.tick(half_day) == []
    tasks = scheduler.tick(half_day.replace(hour=16))
    assert tasks[-1].kind == "daily_review.generate"


def test_legacy_cycle_is_deduplicated_then_expires_at_half_day_close(
    tmp_path, monkeypatch
):
    from trading_platform_api.core.models import AgentTask
    from trading_platform_api.core.sqlite_store import SQLiteStore

    store = SQLiteStore(tmp_path / "upgrade.db")
    store.save_automation(AutomationState(level="auto"))
    scheduler = Scheduler(store, ScheduleConfig(watchlist=("X",)))
    legacy = AgentTask(
        agent_id=scheduler.agent_id(),
        kind="pipeline.run_cycle",
        payload={"schedule_date": "2025-11-28", "schedule_job": "pre_open_cycle"},
    )
    store.add_task(legacy)
    now = datetime(2025, 11, 28, 12, 0, tzinfo=NEW_YORK)
    assert "pipeline.run_cycle" not in {job.kind for job in scheduler.tick(now)}
    worker = AgentTaskWorker(store)
    worker.register("pipeline.run_cycle", lambda task: {"ran": True})
    monkeypatch.setattr(
        "trading_platform_api.ops.worker.utc_now", lambda: now.replace(hour=13)
    )
    assert worker.run_once(limit=1).failed == 0
    assert store.get_task(legacy.id).result == {"skipped": "expired in queue"}
