"""The in-memory and SQLite stores share RecordStore; check they answer the same."""

from datetime import UTC, datetime, timedelta

import pytest

from trading_platform_api.core.models import (
    Agent,
    AgentMessage,
    AgentRole,
    AgentTask,
    CreditEntry,
    ObservationRecord,
    PortfolioPosition,
    ResearchDocument,
)
from trading_platform_api.core.sqlite_store import SQLiteStore
from trading_platform_api.core.store import InMemoryStore, document_id


@pytest.fixture(params=["memory", "sqlite"])
def store(request, tmp_path):
    if request.param == "memory":
        return InMemoryStore()
    return SQLiteStore(tmp_path / "s.db")


def _at(minutes: int) -> datetime:
    return datetime(2026, 1, 5, 15, 0, tzinfo=UTC) + timedelta(minutes=minutes)


def test_tasks_and_messages_filter_and_sort_oldest_first(store):
    agent = store.add_agent(Agent(name="a", role=AgentRole.RISK))
    other = store.add_agent(Agent(name="b", role=AgentRole.RISK))
    for minutes, owner in ((3, agent), (1, agent), (2, other)):
        store.add_task(AgentTask(agent_id=owner.id, kind="k", created_at=_at(minutes)))
        store.add_message(
            AgentMessage(
                agent_id=owner.id, kind="k", content="m", created_at=_at(minutes)
            )
        )
    assert [t.created_at for t in store.list_tasks()] == [_at(1), _at(2), _at(3)]
    mine = store.list_tasks_for_agent(agent.id)
    assert [t.created_at for t in mine] == [_at(1), _at(3)]
    assert len(store.list_tasks(limit=2)) == 2
    theirs = store.list_messages_for_agent(other.id)
    assert [m.created_at for m in theirs] == [_at(2)]


def test_symbol_filter_ignores_case_and_sorts_newest_first(store):
    for minutes, symbol in ((1, "aapl"), (2, "MSFT"), (3, "AAPL")):
        store.save_observation(
            ObservationRecord(
                symbol=symbol,
                strategy_id="s",
                trigger_kind="t",
                created_at=_at(minutes),
            )
        )
    found = store.list_observations(symbol=" aapl")
    assert [o.created_at for o in found] == [_at(3), _at(1)]


def test_positions_are_keyed_by_upper_case_symbol(store):
    store.save_position(PortfolioPosition(symbol="nvda", quantity=2, average_price=10))
    assert store.get_position("NVDA").quantity == 2


def test_documents_are_insert_if_absent(store):
    doc = ResearchDocument(
        id=document_id("news", "AAPL", "a"),
        symbol="AAPL",
        kind="news",
        published_at=_at(0),
        title="t",
        body="b",
    )
    assert store.save_research_documents([doc, doc]) == 1
    assert store.save_research_documents([doc]) == 0
    assert store.list_research_document_symbols("news") == ["AAPL"]
    assert [d.id for d in store.list_research_documents("AAPL", "news")] == [doc.id]


def test_credit_entries_are_insert_if_absent(store):
    entry = CreditEntry(
        id="run:risk:direction",
        kind="direction",
        key="k",
        role="risk",
        research_run_id="run",
        scope="paper",
        symbol="AAPL",
        trade_date="2026-01-05",
        resolution_date="2026-01-12",
        s=0.5,
        points=50,
    )
    assert store.add_credit_entry(entry) is True
    assert store.add_credit_entry(entry) is False
    assert [e.id for e in store.list_credit_entries()] == [entry.id]
