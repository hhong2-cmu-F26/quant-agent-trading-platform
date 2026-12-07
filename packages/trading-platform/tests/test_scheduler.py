from datetime import datetime, time

from trading_platform_api.ops.scheduler import NEW_YORK, ScheduleConfig, Scheduler
from trading_platform_api.core.store import InMemoryStore
from trading_platform_api.ops.worker import AgentTaskWorker
from trading_platform_api.ops.worker_service import WorkerService, WorkerServiceConfig


def at(day, hh, mm):
    return datetime(2025, 3, day, hh, mm, tzinfo=NEW_YORK)  # 2025-03-03 is a Monday


def make(watchlist=("AAPL", "MSFT")):
    store = InMemoryStore()
    return store, Scheduler(
        store, ScheduleConfig(watchlist=watchlist, analysts=("market",))
    )


def test_jobs_queue_once_after_their_time():
    store, scheduler = make()
    assert scheduler.tick(at(3, 8, 59)) == []
    first = scheduler.tick(at(3, 9, 1))
    assert [t.kind for t in first] == ["pipeline.run_cycle"]
    assert first[0].payload == {
        "watchlist": ["AAPL", "MSFT"],
        "analysts": ["market"],
        "schedule_job": "pre_open_cycle",
        "schedule_date": "2025-03-03",
        "trade_date": "2025-03-03",
    }
    assert scheduler.tick(at(3, 12, 0)) == []
    assert sorted(t.kind for t in scheduler.tick(at(3, 17, 0))) == [
        "daily_review.generate",
        "market_data.ingest_fundamentals",
        "market_data.ingest_news",
        "market_data.ingest_relations",
        "research.settle_decisions",
    ]
    assert scheduler.tick(at(3, 18, 0)) == []
    assert (
        len(scheduler.tick(at(4, 15, 0))) == 1
    )  # the pre-open cycle, late but before the close
    assert len(scheduler.tick(at(4, 17, 0))) == 5


def test_a_pre_open_cycle_is_skipped_after_the_close():
    store, scheduler = make()
    queued = scheduler.tick(at(3, 17, 0))  # the worker first ticks after the close
    assert "pipeline.run_cycle" not in {t.kind for t in queued}
    assert len(queued) == 5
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
    assert scheduler.tick(at(8, 10, 0)) == []  # Saturday
    store, scheduler = make(watchlist=())
    assert [t.kind for t in scheduler.tick(at(3, 9, 30))] == []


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
    scheduler = Scheduler(store, ScheduleConfig(watchlist=("AAPL",)))
    good_friday = datetime(2025, 4, 18, 17, 0, tzinfo=NEW_YORK)
    assert scheduler.tick(good_friday) == []
    monkeypatch.setenv("TRADING_PLATFORM_MARKET_CLOSED_DATES", "2025-01-09")
    assert scheduler.tick(datetime(2025, 1, 9, 17, 0, tzinfo=NEW_YORK)) == []
    assert len(scheduler.tick(datetime(2025, 1, 10, 17, 0, tzinfo=NEW_YORK))) == 5


def test_tick_command_queues_due_jobs_once(monkeypatch, tmp_path, capsys):
    from trading_platform_api.ops import scheduler as scheduler_module
    from trading_platform_api.ops import worker_service
    from trading_platform_api.core.sqlite_store import SQLiteStore

    monkeypatch.setenv("TRADING_PLATFORM_DB_PATH", str(tmp_path / "tick.db"))
    monkeypatch.setenv("TRADING_PLATFORM_WATCHLIST", "AAPL")
    real_tick = scheduler_module.Scheduler.tick
    monkeypatch.setattr(
        scheduler_module.Scheduler,
        "tick",
        lambda self, now=None: real_tick(self, at(3, 17, 0)),
    )

    assert worker_service.main(["--tick"]) == 0
    assert "queued=5" in capsys.readouterr().out  # after the close: no pre-open cycle
    assert worker_service.main(["--tick"]) == 0
    assert "queued=0" in capsys.readouterr().out
    assert (
        len(SQLiteStore(tmp_path / "tick.db").list_tasks(status="pending", limit=100))
        == 5
    )
