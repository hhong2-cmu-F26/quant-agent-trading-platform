from datetime import UTC, datetime

import pytest

from trading_platform_api.ops.agent_os import AgentOS
from trading_platform_api.broker.gateway import MockRobinhoodGateway
from trading_platform_api.data.documents import (
    DocumentIngestionService,
    DocumentSources,
    stored_fundamentals,
    stored_news,
)
from trading_platform_api.core.models import Agent, AgentRole, AgentTask
from trading_platform_api.trading.orders import OrderWorkflow
from trading_platform_api.research.tools.research_tools import (
    DataSources,
    build_fundamentals_tools,
    build_news_tools,
)
from trading_platform_api.trading.risk import RiskEngine
from trading_platform_api.core.sqlite_store import SQLiteStore
from trading_platform_api.core.store import InMemoryStore
from trading_platform_api.ops.worker import MarketDataTaskHandlers


def at(day, hour=15):
    return datetime(2025, 3, day, hour, tzinfo=UTC)


class FakeYahoo:
    def __init__(self):
        self.articles = [
            {
                "title": "Old story",
                "summary": "a",
                "publisher": "Wire",
                "link": "https://x/1",
                "pub_date": at(3),
            },
            {
                "title": "New story",
                "summary": "b",
                "publisher": "Wire",
                "link": "https://x/2",
                "pub_date": at(10),
            },
            {
                "title": "Undated",
                "summary": "c",
                "publisher": "Wire",
                "link": "https://x/3",
                "pub_date": None,
            },
        ]
        self.live_calls = 0

    def news_articles(self, ticker):
        return list(self.articles)

    def fundamentals(self, ticker, as_of_date=None):
        self.live_calls += 1
        return f"PE Ratio (TTM): 30 for {ticker}"

    def news(self, ticker, start, end):
        self.live_calls += 1
        return "live news"


def make_store(kind, tmp_path):
    return InMemoryStore() if kind == "memory" else SQLiteStore(tmp_path / "docs.db")


@pytest.mark.parametrize("kind", ["memory", "sqlite"])
def test_news_is_stored_once_and_read_point_in_time(kind, tmp_path):
    store = make_store(kind, tmp_path)
    service = DocumentIngestionService(
        store, DocumentSources(FakeYahoo()), clock=lambda: at(11)
    )
    first = service.ingest_news("aapl")
    assert first == {
        "symbol": "AAPL",
        "fetched": 3,
        "saved": 2,
        "already_stored": 0,
        "skipped_undated": 1,
    }
    assert service.ingest_news("AAPL")["saved"] == 0  # same articles again

    as_of_5th = stored_news(store, "AAPL", "2025-03-01", "2025-03-05")
    assert "Old story" in as_of_5th and "New story" not in as_of_5th
    assert "New story" in stored_news(store, "AAPL", "2025-03-01", "2025-03-10")
    assert stored_news(store, "AAPL", "2025-02-01", "2025-02-28") is None
    assert stored_news(store, "MSFT", "2025-03-01", "2025-03-10") is None


@pytest.mark.parametrize("kind", ["memory", "sqlite"])
def test_fundamentals_snapshots_are_readable_from_their_fetch_date(kind, tmp_path):
    store = make_store(kind, tmp_path)
    clock = iter([at(4), at(12)])
    service = DocumentIngestionService(
        store,
        DocumentSources(
            FakeYahoo(), statements=lambda s: {"balance_sheet": "assets 10"}
        ),
        clock=lambda: next(clock),
    )
    assert service.ingest_fundamentals("AAPL")["sections"] == [
        "overview",
        "balance_sheet",
    ]
    service.ingest_fundamentals("AAPL")

    assert (
        stored_fundamentals(store, "AAPL", "2025-03-03") is None
    )  # nothing fetched yet
    snapshot = stored_fundamentals(store, "AAPL", "2025-03-08")
    assert (
        "as fetched on 2025-03-04" in snapshot
        and "assets 10" in snapshot
        and "PE Ratio" in snapshot
    )
    assert "as fetched on 2025-03-12" in stored_fundamentals(
        store, "AAPL", "2025-03-20"
    )


def test_a_failing_source_is_recorded_and_the_rest_kept():
    store = InMemoryStore()

    def broken(symbol):
        raise RuntimeError("SEC down")

    result = DocumentIngestionService(
        store, DocumentSources(FakeYahoo(), statements=broken), clock=lambda: at(4)
    ).ingest_fundamentals("AAPL")
    assert result["sections"] == ["overview"] and result["errors"] == [
        "statements: RuntimeError: SEC down"
    ]


def test_agent_tools_read_stored_documents_first():
    store = InMemoryStore()
    yahoo = FakeYahoo()
    DocumentIngestionService(
        store, DocumentSources(yahoo), clock=lambda: at(4)
    ).ingest_fundamentals("AAPL")
    DocumentIngestionService(
        store, DocumentSources(yahoo), clock=lambda: at(11)
    ).ingest_news("AAPL")
    yahoo.live_calls = 0
    sources = DataSources(yahoo=yahoo)
    state = {"ticker": "AAPL", "trade_date": "2025-03-10"}

    get_news = build_news_tools(yahoo, sources, store)[0]
    text = get_news.func(start_date="2025-03-01", end_date="2025-03-10", **state)
    assert "New story" in text and yahoo.live_calls == 0

    get_fundamentals = build_fundamentals_tools(yahoo, sources, store)[0]
    assert "as fetched on 2025-03-04" in get_fundamentals.func(
        curr_date="2025-03-10", **state
    )
    assert yahoo.live_calls == 0

    # No stored news in the window: the vendor is asked.
    assert (
        get_news.func(start_date="2025-02-01", end_date="2025-02-20", **state)
        == "live news"
    )


def test_worker_tasks_ingest_each_symbol():
    store = InMemoryStore()
    workflow = OrderWorkflow(store, RiskEngine(), MockRobinhoodGateway())
    documents = DocumentIngestionService(
        store, DocumentSources(FakeYahoo()), clock=lambda: at(11)
    )
    handlers = MarketDataTaskHandlers(store, workflow, documents=documents)
    agent = AgentOS(store).register_agent(
        Agent(name="data", role=AgentRole.DATA_QUALITY)
    )
    task = AgentTask(
        agent_id=agent.id,
        kind="market_data.ingest_news",
        payload={"symbols": ["AAPL", "MSFT"]},
    )
    assert [r["symbol"] for r in handlers.ingest_news(task)["results"]] == [
        "AAPL",
        "MSFT",
    ]
    assert [r["symbol"] for r in handlers.ingest_fundamentals(task)["results"]] == [
        "AAPL",
        "MSFT",
    ]
