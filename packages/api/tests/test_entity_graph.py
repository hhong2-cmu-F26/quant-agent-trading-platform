"""Phase K.4 entity graph: links between followed companies from stored documents."""

from __future__ import annotations

import importlib
import json
from datetime import UTC, datetime

import pandas as pd
from fastapi.testclient import TestClient

from trading_platform_api.data.documents import DocumentIngestionService
from trading_platform_api.data.vendors.yahoo_research import YahooResearchVendor
from trading_platform_api.models import ResearchDocument
from trading_platform_api.research.entity_graph import (
    build_entity_graph,
    entity_links,
    short_name,
)
from trading_platform_api.research.research_tools import (
    DataSources,
    build_fundamentals_tools,
)
from trading_platform_api.sqlite_store import SQLiteStore
from trading_platform_api.store import InMemoryStore, document_id


def at(day: int, hour: int = 15) -> datetime:
    return datetime(2025, 3, day, hour, tzinfo=UTC)


def overview(symbol: str, name: str, sector: str, industry: str, day: int):
    return ResearchDocument(
        id=document_id("fundamentals", symbol, f"overview|{day}"),
        kind="fundamentals",
        symbol=symbol,
        title="overview",
        body=f"Name: {name}\nSector: {sector}\nIndustry: {industry}\nBeta: 1.2",
        published_at=at(day),
    )


def news(symbol: str, title: str, body: str, day: int):
    return ResearchDocument(
        id=document_id("news", symbol, title),
        kind="news",
        symbol=symbol,
        title=title,
        body=body,
        published_at=at(day),
    )


def holders(symbol: str, rows: list[dict], day: int):
    return ResearchDocument(
        id=document_id("holders", symbol, str(day)),
        kind="holders",
        symbol=symbol,
        title="top holders",
        body=json.dumps(rows),
        published_at=at(day),
    )


class FakeYahoo:
    def holders(self, ticker):
        return [
            {
                "holder": "Vanguard Group Inc",
                "type": "institution",
                "pct_held": 0.09,
                "shares": 1.0,
                "date_reported": "2025-03-01",
            }
        ]


def seeded(store):
    store.save_research_documents(
        [
            overview("NVDA", "NVIDIA Corporation", "Technology", "Semiconductors", 2),
            overview(
                "AMD", "Advanced Micro Devices, Inc.", "Technology", "Semiconductors", 2
            ),
            overview("AAPL", "Apple Inc.", "Technology", "Consumer Electronics", 2),
            overview("XOM", "Exxon Mobil Corporation", "Energy", "Oil & Gas", 2),
            news(
                "NVDA",
                "Chip demand",
                "Shares rose. Taiwan's TSMC supplies chips to NVIDIA. Rival Advanced Micro Devices "
                "(NASDAQ: AMD) also gained.",
                5,
            ),
            news("NVDA", "Late story", "Apple is a customer of NVIDIA.", 20),
            holders(
                "NVDA",
                [
                    {"holder": "Vanguard Group Inc", "pct_held": 0.089},
                    {"holder": "BlackRock Inc.", "pct_held": 0.071},
                ],
                3,
            ),
            holders("AAPL", [{"holder": "Vanguard Group Inc", "pct_held": 0.085}], 3),
        ]
    )


def test_short_name_drops_legal_suffixes():
    assert short_name("Advanced Micro Devices, Inc.") == "Advanced Micro Devices"
    assert short_name("Exxon Mobil Corporation") == "Exxon Mobil"
    assert short_name("Apple Inc.") == "Apple"


def test_graph_links_companies_point_in_time():
    store = InMemoryStore()
    seeded(store)
    graph = build_entity_graph(store, "2025-03-10")

    relations = {(e.source, e.target, e.relation) for e in graph.edges}
    assert ("company:NVDA", "industry:Semiconductors", "in_industry") in relations
    assert ("company:AMD", "industry:Semiconductors", "in_industry") in relations
    assert ("holder:Vanguard Group Inc", "company:AAPL", "holds") in relations

    news_edges = [e for e in graph.edges if e.relation == "news"]
    assert [(e.target, e.detail.split(":")[0]) for e in news_edges] == [
        ("company:AMD", "competitor")
    ]
    # the story published on the 20th isn't known on the 10th
    assert not any("Late story" in e.detail for e in graph.edges)
    later = build_entity_graph(store, "2025-03-21")
    assert any(
        e.target == "company:AAPL" and e.detail.startswith("customer")
        for e in later.edges
    )
    # before any document was published there is nothing
    assert build_entity_graph(store, "2025-03-01").edges == []


def test_rendered_links_name_peers_holders_and_news():
    store = InMemoryStore()
    seeded(store)
    text = entity_links(store, "nvda", "2025-03-10")
    assert "NVIDIA Corporation" in text
    assert (
        "Same industry among followed companies: AMD (Advanced Micro Devices, Inc.)"
        in text
    )
    assert (
        "Vanguard Group Inc: 8.90% held; also holds AAPL (snapshot 2025-03-03)" in text
    )
    assert text.index("Vanguard") < text.index("BlackRock")
    assert "[competitor]: Chip demand (2025-03-05)" in text
    assert "XOM" not in text
    assert "no stored documents" in entity_links(store, "TSLA", "2025-03-10")


def test_politician_trades_are_known_from_their_disclosure_date():
    store = InMemoryStore()
    seeded(store)
    trades = [
        {
            "politician_name": "Jane Doe",
            "party": "D",
            "transaction_type": "buy",
            "transaction_date": "2025-02-20",
            "disclosure_date": "2025-03-08",
            "amount_range": {"min": 1001, "max": 15000},
        },
        {"politician_name": "No Date", "transaction_type": "sell"},
    ]
    service = DocumentIngestionService(
        store, FakeYahoo(), clock=lambda: at(9), politician_trades=lambda s: trades
    )
    result = service.ingest_politician_trades("NVDA")
    assert result["trades"] == 1 and result["skipped_undated"] == 1
    assert service.ingest_politician_trades("NVDA")["saved"] == 0  # stored once

    assert "Politician trades" not in entity_links(store, "NVDA", "2025-03-07")
    text = entity_links(store, "NVDA", "2025-03-08")
    assert (
        "Jane Doe (D): buy traded 2025-02-20 $1001-$15000 (disclosed 2025-03-08)"
        in text
    )

    no_source = DocumentIngestionService(store, FakeYahoo())
    assert "skipped" in no_source.ingest_politician_trades("NVDA")


def test_holders_ingested_once_a_day():
    store = InMemoryStore()
    service = DocumentIngestionService(store, FakeYahoo(), clock=lambda: at(9))
    assert service.ingest_holders("AAPL")["saved"] == 1
    assert service.ingest_holders("AAPL")["saved"] == 0
    (doc,) = store.list_research_documents("AAPL", "holders")
    assert json.loads(doc.body)[0]["holder"] == "Vanguard Group Inc"


def test_yahoo_holders_rows():
    frames = {
        "institutional_holders": pd.DataFrame(
            [
                {
                    "Date Reported": pd.Timestamp("2024-12-31"),
                    "Holder": "Vanguard Group Inc",
                    "pctHeld": 0.09,
                    "Shares": 100,
                }
            ]
        ),
        "mutualfund_holders": pd.DataFrame(),
    }

    class Ticker:
        institutional_holders = frames["institutional_holders"]
        mutualfund_holders = frames["mutualfund_holders"]

    rows = YahooResearchVendor(ticker_factory=lambda s: Ticker()).holders("AAPL")
    assert rows == [
        {
            "holder": "Vanguard Group Inc",
            "type": "institution",
            "pct_held": 0.09,
            "shares": 100.0,
            "date_reported": "2024-12-31",
        }
    ]


def test_sqlite_lists_document_symbols(tmp_path):
    store = SQLiteStore(tmp_path / "db.sqlite")
    seeded(store)
    assert store.list_research_document_symbols("holders") == ["AAPL", "NVDA"]
    assert store.list_research_document_symbols("fundamentals") == [
        "AAPL",
        "AMD",
        "NVDA",
        "XOM",
    ]
    assert "AMD" in entity_links(store, "NVDA", "2025-03-10")


def test_fundamentals_analyst_gets_the_entity_tool():
    store = InMemoryStore()
    seeded(store)
    tools = build_fundamentals_tools(FakeYahoo(), DataSources(yahoo=FakeYahoo()), store)
    tool = next(t for t in tools if t.name == "get_entity_links")
    text = tool.func(curr_date="2025-03-10", ticker="NVDA", trade_date="2025-03-10")
    assert "Semiconductors" in text
    assert not any(
        t.name == "get_entity_links"
        for t in build_fundamentals_tools(FakeYahoo(), DataSources(yahoo=FakeYahoo()))
    )


def test_entity_graph_endpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DB_PATH", str(tmp_path / "api.db"))
    import trading_platform_api.main as main

    main = importlib.reload(main)
    seeded(main.repository)
    client = TestClient(main.app)
    data = client.get("/research/entity-graph?symbol=NVDA&as_of=2025-03-10").json()
    assert any(n["id"] == "company:AMD" for n in data["nodes"])
    assert "AMD" in data["links"]
    assert client.get("/research/entity-graph?as_of=March").status_code == 400


def test_worker_ingests_relations_for_each_symbol():
    from trading_platform_api.agent_os import AgentOS
    from trading_platform_api.broker import MockRobinhoodGateway
    from trading_platform_api.models import Agent, AgentRole, AgentTask
    from trading_platform_api.orders import OrderWorkflow
    from trading_platform_api.risk import RiskEngine
    from trading_platform_api.worker import MarketDataTaskHandlers

    store = InMemoryStore()
    workflow = OrderWorkflow(store, RiskEngine(), MockRobinhoodGateway())
    documents = DocumentIngestionService(store, FakeYahoo(), clock=lambda: at(9))
    handlers = MarketDataTaskHandlers(store, workflow, documents=documents)
    agent = AgentOS(store).register_agent(
        Agent(name="data", role=AgentRole.DATA_QUALITY)
    )
    task = AgentTask(
        agent_id=agent.id,
        kind="market_data.ingest_relations",
        payload={"symbols": ["AAPL", "MSFT"]},
    )
    results = handlers.ingest_relations(task)["results"]
    assert [r["holders"]["symbol"] for r in results] == ["AAPL", "MSFT"]
    assert all("skipped" in r["politician_trades"] for r in results)
    assert store.list_research_document_symbols("holders") == ["AAPL", "MSFT"]
