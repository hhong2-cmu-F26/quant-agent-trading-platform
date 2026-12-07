"""Phase K.4 entity graph: links between followed companies from stored documents."""

from __future__ import annotations

import importlib
import json
from datetime import UTC, datetime

import pandas as pd
from fastapi.testclient import TestClient

from trading_platform_api.data.documents import (
    DocumentIngestionService,
    DocumentSources,
)
from trading_platform_api.data.vendors.yahoo_research import YahooResearchVendor
from trading_platform_api.core.models import ResearchDocument
from trading_platform_api.research.tools.entity_graph import (
    build_entity_graph,
    entity_links,
    short_name,
)
from trading_platform_api.research.tools.research_tools import (
    DataSources,
    build_fundamentals_tools,
)
from trading_platform_api.core.sqlite_store import SQLiteStore
from trading_platform_api.core.store import InMemoryStore, document_id
from builders import REQUIRED, with_defaults


def at(day: int, hour: int = 15) -> datetime:
    return datetime(2025, 3, day, hour, tzinfo=UTC)


def overview(symbol: str, name: str, **fields):
    f = with_defaults(
        {"sector": REQUIRED, "industry": REQUIRED, "day": REQUIRED}, fields
    )
    sector, industry, day = f.sector, f.industry, f.day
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
            overview(
                "NVDA",
                "NVIDIA Corporation",
                sector="Technology",
                industry="Semiconductors",
                day=2,
            ),
            overview(
                "AMD",
                "Advanced Micro Devices, Inc.",
                sector="Technology",
                industry="Semiconductors",
                day=2,
            ),
            overview(
                "AAPL",
                "Apple Inc.",
                sector="Technology",
                industry="Consumer Electronics",
                day=2,
            ),
            overview(
                "XOM",
                "Exxon Mobil Corporation",
                sector="Energy",
                industry="Oil & Gas",
                day=2,
            ),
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
        store,
        DocumentSources(FakeYahoo(), politician_trades=lambda s: trades),
        clock=lambda: at(9),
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

    no_source = DocumentIngestionService(store, DocumentSources(FakeYahoo()))
    assert "skipped" in no_source.ingest_politician_trades("NVDA")


def test_holders_ingested_once_a_day():
    store = InMemoryStore()
    service = DocumentIngestionService(
        store, DocumentSources(FakeYahoo()), clock=lambda: at(9)
    )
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
    import trading_platform_api.api.wiring as wiring
    from trading_platform_api.main import app

    wiring = importlib.reload(wiring)
    seeded(wiring.repository)
    client = TestClient(app)
    data = client.get("/research/entity-graph?symbol=NVDA&as_of=2025-03-10").json()
    assert any(n["id"] == "company:AMD" for n in data["nodes"])
    assert "AMD" in data["links"]
    assert client.get("/research/entity-graph?as_of=March").status_code == 400


def test_worker_ingests_relations_for_each_symbol():
    from trading_platform_api.ops.agent_os import AgentOS
    from trading_platform_api.broker.gateway import MockRobinhoodGateway
    from trading_platform_api.core.models import Agent, AgentRole, AgentTask
    from trading_platform_api.trading.orders import OrderWorkflow
    from trading_platform_api.trading.risk import RiskEngine
    from trading_platform_api.ops.worker import MarketDataTaskHandlers

    store = InMemoryStore()
    workflow = OrderWorkflow(store, RiskEngine(), MockRobinhoodGateway())
    documents = DocumentIngestionService(
        store, DocumentSources(FakeYahoo()), clock=lambda: at(9)
    )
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


def test_names_match_case_sensitively():
    store = InMemoryStore()
    store.save_research_documents(
        [
            overview(
                "TGT",
                "Target Corporation",
                sector="Consumer",
                industry="Discount Stores",
                day=2,
            ),
            overview(
                "NVDA",
                "NVIDIA Corporation",
                sector="Technology",
                industry="Semiconductors",
                day=2,
            ),
            news("NVDA", "Upgrade", "Analysts raised the price target.", 5),
            news("NVDA", "Retail", "Target will stock NVIDIA devices.", 6),
        ]
    )
    edges = [
        e for e in build_entity_graph(store, "2025-03-10").edges if e.relation == "news"
    ]
    assert [e.detail for e in edges] == ["mention: Retail"]


def test_requested_symbol_survives_the_company_cap(monkeypatch):
    import trading_platform_api.research.tools.entity_graph as module

    monkeypatch.setattr(module, "MAX_COMPANIES", 2)
    store = InMemoryStore()
    seeded(store)  # AAPL, AMD, NVDA, XOM
    text = entity_links(store, "XOM", "2025-03-10")
    assert "Exxon Mobil Corporation" in text and "first 2 followed" in text


def test_politician_party_is_kept_and_news_is_listed_once():
    store = InMemoryStore()
    seeded(store)
    for i, party in enumerate(["D", None]):
        store.save_research_documents(
            [
                ResearchDocument(
                    id=document_id("politician_trades", "NVDA", str(i)),
                    kind="politician_trades",
                    symbol="NVDA",
                    title="Jane Doe",
                    body=json.dumps(
                        {"politician": "Jane Doe", "party": party, "type": "buy"}
                    ),
                    published_at=at(4 + i),
                )
            ]
        )
    # the same story stored under both companies
    store.save_research_documents(
        [news("AMD", "Chip demand", "NVIDIA (NASDAQ: NVDA) rose.", 5)]
    )
    text = entity_links(store, "NVDA", "2025-03-10")
    assert text.count("Jane Doe (D)") == 2
    assert text.count("Chip demand") == 1


def test_one_failing_source_does_not_stop_relation_ingestion():
    from trading_platform_api.broker.gateway import MockRobinhoodGateway
    from trading_platform_api.core.models import AgentTask
    from trading_platform_api.trading.orders import OrderWorkflow
    from trading_platform_api.trading.risk import RiskEngine
    from trading_platform_api.ops.worker import MarketDataTaskHandlers

    def down(symbol):
        raise RuntimeError("MCP down")

    store = InMemoryStore()
    documents = DocumentIngestionService(
        store, DocumentSources(FakeYahoo(), politician_trades=down), clock=lambda: at(9)
    )
    handlers = MarketDataTaskHandlers(
        store,
        OrderWorkflow(store, RiskEngine(), MockRobinhoodGateway()),
        documents=documents,
    )
    task = AgentTask(
        agent_id="a",
        kind="market_data.ingest_relations",
        payload={"symbols": ["AAPL", "MSFT"]},
    )
    results = handlers.ingest_relations(task)["results"]
    assert [r["holders"]["saved"] for r in results] == [1, 1]
    assert all("MCP down" in r["politician_trades"]["error"] for r in results)


def test_robinhood_trades_source_is_built_on_first_use(monkeypatch):
    import trading_platform_api.broker.factory as broker_factory
    import trading_platform_api.data.vendors.robinhood as robinhood
    from trading_platform_api.ops.worker import robinhood_politician_trades

    monkeypatch.delenv("TRADING_PLATFORM_DISABLED_VENDORS", raising=False)
    monkeypatch.setattr(broker_factory, "robinhood_credentials_available", lambda: True)

    def broken():
        raise ValueError("bad transport settings")

    monkeypatch.setattr(
        robinhood.RobinhoodResearchVendor, "from_env", classmethod(lambda cls: broken())
    )
    fetch = robinhood_politician_trades()  # building the source doesn't touch Robinhood
    assert fetch is not None
    try:
        fetch("AAPL")
    except ValueError as exc:
        assert "bad transport" in str(exc)
    else:
        raise AssertionError("expected the transport error on first use")


def test_missing_report_date_is_none():
    from trading_platform_api.data.vendors.yahoo_research import _day_text

    assert _day_text(pd.NaT) is None
    assert _day_text(float("nan")) is None
    assert _day_text(pd.Timestamp("2024-12-31")) == "2024-12-31"
    assert _day_text("2024-12-31T00:00:00") == "2024-12-31"
