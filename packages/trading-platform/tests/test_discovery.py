from datetime import datetime, timedelta, UTC
from types import SimpleNamespace

import pytest

from trading_platform_api.core.market_data import PriceBar
from trading_platform_api.core.models import (
    AgentTask,
    ResearchDocument,
    ResearchRun,
    PortfolioPosition,
    AutomationState,
    LoopReport,
)
from trading_platform_api.core.store import InMemoryStore
from trading_platform_api.ops import discovery as d, screen
from trading_platform_api.ops.scheduler import ScheduleConfig
from trading_platform_api.ops.worker import PipelineTaskHandlers
from trading_platform_api.ops.cycle import PipelineService
from trading_platform_api.strategies.parameter_governance import (
    ParameterGovernanceService,
)
from test_research_pipeline import build

NOW = datetime(2025, 3, 3, 14, tzinfo=UTC)


@pytest.fixture
def book(monkeypatch):
    monkeypatch.setattr(d, "utc_now", lambda: NOW)
    monkeypatch.delenv("TRADING_PLATFORM_LLM_DAILY_TOKEN_BUDGET", raising=False)
    return build()


def bar(symbol, stamp, value):
    return PriceBar(
        symbol=symbol,
        timestamp=stamp,
        open=value,
        low=value,
        high=value,
        close=value,
        volume=100,
    )


def doc(key, kind, when, **kwargs):
    return ResearchDocument(
        id=key,
        kind=kind,
        symbol="ABC",
        published_at=when,
        fetched_at=kwargs.pop("fetched", when),
        **kwargs,
    )


def test_priority_and_point_in_time(book, monkeypatch):
    store, wf, *_ = book
    wf.broker.positions = [PortfolioPosition(symbol="H", quantity=3, average_price=42)]
    store.save_research_documents(
        [
            doc("a", "filing", NOW - timedelta(hours=1), title="8-K"),
            doc("b", "form4", NOW, fetched=NOW + timedelta(minutes=2)),
            doc("c", "news", NOW + timedelta(hours=1)),
        ]
    )
    store.save_price_bars(
        [bar("ABC", NOW - timedelta(days=3), 100), bar("ABC", NOW, 900)]
    )
    monkeypatch.setenv("TRADING_PLATFORM_DISCOVERY_MAX_SLOTS", "2")
    config = ScheduleConfig(watchlist=("PIN",), universe=("ZZZZ", "ABC"))
    result = d.discover(wf, config)
    assert result["selected"] == ["H", "PIN"]
    by = {r["symbol"]: r for r in result["candidates"]}
    assert by["ZZZZ"]["reason"] == "filtered"
    assert by["ABC"]["signals"] == {"event": 1}
    assert by["ABC"]["price"] == 100 and by["ABC"]["reason"] == "slot limit"
    assert d.discover(wf, ScheduleConfig()) == result


def test_slot_budget_and_cooldown(book, monkeypatch):
    store, wf, *_ = book
    monkeypatch.setenv("TRADING_PLATFORM_LLM_DAILY_TOKEN_BUDGET", "250")
    for i, symbol in enumerate(["ABC", "NEW", "THIRD"]):
        store.save_research_run(
            ResearchRun(
                symbol=symbol,
                trade_date="2025-02-28",
                created_at=NOW - timedelta(days=3),
                usage={"total_tokens": [90, 100, 400][i]},
            )
        )
    store.save_research_documents([doc("a", "filing", NOW, title="10-Q")])
    screen_data = d.discover(wf, ScheduleConfig(universe=("ABC", "NEW", "THIRD")))
    assert screen_data["slots"] == 2 and screen_data["selected"] == ["ABC"]
    assert {r["reason"] for r in screen_data["candidates"]} == {"ranked", "cooldown"}


def test_followed_list_turnover(monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DISCOVERY_TOP_K", "2")
    monkeypatch.setenv("TRADING_PLATFORM_DISCOVERY_SWAPS", "1")
    rows = [dict(symbol=s, eligible=True, pinned=False, held=False) for s in "ABCD"]
    result = d.follow(rows, {"C": "2025-02-28", "D": "2025-01-10"}, NOW.date())
    assert set(result) == {"C", "A"}


def test_cycle_uses_frozen_list(book, monkeypatch):
    store, wf, ingestion, research, agent = book
    monkeypatch.setattr("trading_platform_api.ops.worker.utc_now", lambda: NOW)
    d.discover(wf, ScheduleConfig(watchlist=("AAPL",)))
    handler = PipelineTaskHandlers(PipelineService(wf, research, ingestion))
    task = AgentTask(
        kind="pipeline.run_cycle",
        agent_id=agent.id,
        payload={
            "discovery": True,
            "trade_date": "2025-03-03",
            "watchlist": ["OVERRIDE"],
        },
    )
    result = handler.run_cycle(task)
    assert result["symbols"] == ["AAPL"]
    assert store.list_research_runs()[0].selection["reason"] == "pinned"


def test_settlement_and_ic_for_unselected(book, monkeypatch):
    store, wf, *_ = book
    monkeypatch.setenv("TRADING_PLATFORM_DISCOVERY_MAX_SLOTS", "0")
    store.save_research_documents([doc("a", "filing", NOW, title="8-K")])
    d.discover(wf, ScheduleConfig(universe=("ABC", "XYZ")))
    end = NOW + timedelta(days=7, hours=8)
    for symbol, value in [("ABC", 110), ("XYZ", 90), ("SPY", 101)]:
        store.save_price_bars([bar(symbol, NOW, 100), bar(symbol, end, value)])
    screen.settle(store, end - timedelta(days=1))
    assert "alpha" not in store.loop_reports("discovery")[0].data["candidates"][0]
    result = screen.review(store, end)
    assert result["overall"]["ic"] == pytest.approx(1)
    assert store.loop_reports("discovery")[0].data["candidates"][0][
        "alpha"
    ] == pytest.approx(0.09)


def test_governance_and_replay():
    store = InMemoryStore()
    governance = ParameterGovernanceService(store)
    for params in ({"event": -1}, {"shock": 3}, {"unknown": 1}):
        with pytest.raises(ValueError):
            governance.create_snapshot("discovery_v1", params)
    with pytest.raises(ValueError):
        governance.create_snapshot("discovery_v1", {"event": 1}, active=True)
    store.save_automation(AutomationState(level="propose"))
    for i in (9, 10):
        store.save_loop_report(
            "discovery",
            LoopReport(
                day=NOW.date() - timedelta(days=i),
                data={
                    "candidates": [
                        dict(symbol="A", ranks={"event": 1}, score=1, alpha=0.2),
                        dict(symbol="B", ranks={}, score=0, alpha=-0.1),
                    ]
                },
            ),
        )
    assert screen.review(store, NOW)["replay"]["status"] == "applied"
    assert d.weights(store)["event"] == 1.1


def test_sec_sources(monkeypatch):
    from trading_platform_api.data import discovery_feeds as feeds

    monkeypatch.setattr(feeds, "utc_now", lambda: NOW)
    monkeypatch.setattr(feeds.sec_edgar, "cik_for", lambda s: "123")
    feed = {
        "form": ["4", "8-K", "10-K"],
        "acceptanceDateTime": [NOW.isoformat()] * 2
        + [(NOW - timedelta(days=90)).isoformat()],
        "accessionNumber": ["1", "2", "3"],
    }
    monkeypatch.setattr(
        feeds.sec_edgar, "_fetch_json", lambda url: {"filings": {"recent": feed}}
    )
    assert [doc.kind for doc in feeds.filings("ABC", False)] == ["filing"]
    assert [doc.kind for doc in feeds.filings("ABC", True)] == ["form4", "filing"]
    yahoo = SimpleNamespace(
        ticker_factory=lambda s: SimpleNamespace(
            calendar={"Earnings Date": [NOW.date()]}
        )
    )
    assert feeds.earnings("ABC", yahoo)[0].title == "2025-03-03"


def test_calendar_revisions(book):
    store = book[0]
    first = NOW - timedelta(days=2)
    store.save_research_documents(
        [
            doc("first", "earnings", first, title="2025-03-05"),
            doc("repeat", "earnings", NOW - timedelta(days=1), title="2025-03-05"),
            doc("revision", "earnings", NOW, title="2025-04-15"),
        ]
    )
    assert d._events(store, "ABC", NOW - timedelta(hours=1)) == first
    assert d._events(store, "ABC", NOW) is None


def test_scheduled_config_and_bootstrap(book, monkeypatch):
    from uuid import NAMESPACE_URL, uuid5
    from trading_platform_api.ops.cycle import PipelineConfig
    from datetime import time

    assert PipelineConfig(10, "QQQ").benchmark == "QQQ"
    assert ScheduleConfig(("ABC",), time(8)).pre_open == time(8)
    _, wf, ingestion, research, agent = book
    monkeypatch.setattr("trading_platform_api.ops.worker.utc_now", lambda: NOW)
    monkeypatch.setenv("TRADING_PLATFORM_WATCHLIST", "OTHER")
    calls = []
    monkeypatch.setattr(
        ingestion, "ingest", lambda symbols, **kw: calls.append(symbols)
    )
    handler = PipelineTaskHandlers(PipelineService(wf, research, ingestion))
    slot = uuid5(NAMESPACE_URL, "schedule/2025-03-03/discovery")
    task = AgentTask(
        id=f"task_{slot.hex}",
        kind="discovery.run",
        agent_id=agent.id,
        payload={
            "schedule_date": "2025-03-03",
            "watchlist": ["XYZ"],
            "universe": ["ABC"],
        },
    )
    result = handler.discover(task)
    assert {r["symbol"] for r in result["candidates"]} == {"XYZ", "ABC"}
    assert calls == [["ABC", "XYZ"]]


def test_missing_signal_and_changed_ties():
    store = InMemoryStore()
    rows = [
        dict(symbol="A", ranks={"momentum": 1}, score=1, alpha=-0.1),
        dict(symbol="B", ranks={}, score=0, alpha=0.1),
    ]
    store.save_loop_report(
        "discovery",
        LoopReport(day=NOW.date() - timedelta(days=10), data={"candidates": rows}),
    )
    assert screen.review(store, NOW)["sources"]["momentum"]["sessions"] == 0
    tied = [rows[0], dict(ranks={"event": 1}, alpha=0.1)]
    assert (
        screen._compare([rows, rows, tied], d.WEIGHTS, {**d.WEIGHTS, "momentum": 1.1})
        is None
    )
