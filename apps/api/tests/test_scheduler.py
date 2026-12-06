from datetime import datetime, time

from trading_platform_api.scheduler import NEW_YORK, ScheduleConfig, Scheduler
from trading_platform_api.store import InMemoryStore
from trading_platform_api.worker import AgentTaskWorker
from trading_platform_api.worker_service import WorkerService, WorkerServiceConfig


def at(day, hh, mm):
    return datetime(2025, 3, day, hh, mm, tzinfo=NEW_YORK)  # 2025-03-03 is a Monday


def make(watchlist=("AAPL", "MSFT")):
    store = InMemoryStore()
    return store, Scheduler(store, ScheduleConfig(watchlist=watchlist, analysts=("market",)))


def test_jobs_queue_once_after_their_time():
    store, scheduler = make()
    assert scheduler.tick(at(3, 8, 59)) == []
    first = scheduler.tick(at(3, 9, 1))
    assert [t.kind for t in first] == ["pipeline.run_cycle"]
    assert first[0].payload == {"watchlist": ["AAPL", "MSFT"], "analysts": ["market"], "schedule_job": "pre_open_cycle",
                                "schedule_date": "2025-03-03", "trade_date": "2025-03-03"}
    assert scheduler.tick(at(3, 12, 0)) == []
    assert sorted(t.kind for t in scheduler.tick(at(3, 17, 0))) == [
        "daily_review.generate", "market_data.ingest_fundamentals", "market_data.ingest_news",
        "research.settle_decisions"]
    assert scheduler.tick(at(3, 18, 0)) == []
    assert len(scheduler.tick(at(4, 17, 0))) == 5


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
    WorkerService(AgentTaskWorker(store), WorkerServiceConfig(max_iterations=2, idle_sleep=False),
                  scheduler=scheduler).run()
    assert len(calls) == 2
