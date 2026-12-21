"""Store news and fundamentals as dated documents, and read them point-in-time.

Agents can fetch news and fundamentals live, but a vendor only serves what is
current: Yahoo keeps a few weeks of articles and today's fundamentals. Ingesting
them on a schedule builds a history, so a later backtest or replay can read what
was known on a past date instead of having it withheld.

* News: each article is stored with its publication time. Undated articles are
  skipped, since they can't be placed in time.
* Fundamentals: the overview (and, when available, statements as filed) is
  stored as a snapshot whose ``published_at`` is the fetch time.
* Holders: the top institutional and fund holders, one snapshot a day, published
  at the fetch time. They feed the entity graph (research/tools/entity_graph.py).
* Politician trades: each disclosed trade is its own document, published on its
  disclosure date, so a past date sees only the trades disclosed by then.

Reads take an ``as_of`` and never return a document published after it.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from ..core.models import ResearchDocument, utc_now
from ..core.store import PublishedWindow, Repository, document_id
from .symbols import normalize_symbol


def end_of_day(day: str) -> datetime:
    return datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=UTC) + timedelta(
        days=1, microseconds=-1
    )


@dataclass(frozen=True)
class DocumentSources:
    """Where ingestion reads documents: Yahoo (news, overview, holders), and when
    given, SEC statements and politician trades."""

    yahoo: Any = None
    statements: Callable[[str], dict[str, str]] | None = None
    politician_trades: Callable[[str], list[dict[str, Any]]] | None = None


class DocumentIngestionService:
    def __init__(
        self,
        store: Repository,
        sources: DocumentSources | None = None,
        clock: Callable[[], datetime] = utc_now,
    ):
        sources = sources or DocumentSources()
        yahoo = sources.yahoo
        if yahoo is None:
            from .vendors.yahoo_research import YahooResearchVendor

            yahoo = YahooResearchVendor()
        self.store = store
        self.yahoo = yahoo
        self.statements = sources.statements
        self.clock = clock
        self.politician_trades = sources.politician_trades

    def ingest_news(self, symbol: str) -> dict:
        symbol = normalize_symbol(symbol)
        fetched = self.clock()
        documents, undated = [], 0
        for article in self.yahoo.news_articles(symbol):
            if article.get("pub_date") is None:
                undated += 1
                continue
            key = (
                article.get("link")
                or f"{article.get('title')}|{article['pub_date'].isoformat()}"
            )
            documents.append(
                ResearchDocument(
                    id=document_id("news", symbol, key),
                    kind="news",
                    symbol=symbol,
                    title=article.get("title") or "",
                    body=article.get("summary") or "",
                    source=article.get("publisher") or "",
                    url=article.get("link") or "",
                    availability_status="verified",
                    published_at=article["pub_date"],
                    fetched_at=fetched,
                )
            )
        saved = self.store.save_research_documents(documents)
        result = {
            "symbol": symbol,
            "fetched": len(documents) + undated,
            "saved": saved,
            "already_stored": len(documents) - saved,
            "skipped_undated": undated,
        }
        self.store.audit("research_documents_ingested", kind="news", **result)
        return result

    def ingest_fundamentals(self, symbol: str) -> dict:
        symbol = normalize_symbol(symbol)
        fetched = self.clock()
        sections, errors = [], []
        try:
            sections.append(("overview", self.yahoo.fundamentals(symbol)))
        except Exception as exc:  # noqa: BLE001 - one missing source shouldn't drop the rest
            errors.append(f"overview: {type(exc).__name__}: {exc}")
        if self.statements is not None:
            try:
                sections.extend(self.statements(symbol).items())
            except Exception as exc:  # noqa: BLE001
                errors.append(f"statements: {type(exc).__name__}: {exc}")
        documents = [
            ResearchDocument(
                id=document_id(
                    "fundamentals", symbol, f"{name}|{fetched.date().isoformat()}"
                ),
                kind="fundamentals",
                symbol=symbol,
                title=name,
                body=text,
                source="yfinance" if name == "overview" else "statements",
                availability_status="assumed",
                published_at=fetched,
                fetched_at=fetched,
            )
            for name, text in sections
            if text
        ]
        saved = self.store.save_research_documents(documents)
        result = {
            "symbol": symbol,
            "sections": [d.title for d in documents],
            "saved": saved,
            "errors": errors,
        }
        self.store.audit("research_documents_ingested", kind="fundamentals", **result)
        return result

    def ingest_holders(self, symbol: str) -> dict:
        symbol = normalize_symbol(symbol)
        fetched = self.clock()
        rows = self.yahoo.holders(symbol)
        documents = (
            [
                ResearchDocument(
                    id=document_id("holders", symbol, fetched.date().isoformat()),
                    kind="holders",
                    symbol=symbol,
                    title="top holders",
                    body=json.dumps(rows),
                    source="yfinance",
                    availability_status="assumed",
                    published_at=fetched,
                    fetched_at=fetched,
                )
            ]
            if rows
            else []
        )
        saved = self.store.save_research_documents(documents)
        result = {"symbol": symbol, "holders": len(rows), "saved": saved}
        self.store.audit("research_documents_ingested", kind="holders", **result)
        return result

    def ingest_politician_trades(self, symbol: str) -> dict:
        symbol = normalize_symbol(symbol)
        if self.politician_trades is None:
            return {"symbol": symbol, "skipped": "no politician-trade source"}
        fetched = self.clock()
        documents, undated = [], 0
        for trade in self.politician_trades(symbol):
            disclosed = _disclosure_time(trade.get("disclosure_date"))
            name = str(trade.get("politician_name") or "").strip()
            if disclosed is None or not name:
                undated += 1
                continue
            amount = trade.get("amount_range") or {}
            row = {
                "politician": name,
                "party": trade.get("party"),
                "type": trade.get("transaction_type"),
                "traded": trade.get("transaction_date"),
                "disclosed": disclosed.date().isoformat(),
                "amount_min": amount.get("min"),
                "amount_max": amount.get("max"),
            }
            key = "|".join(
                str(row[k])
                for k in ("politician", "traded", "type", "amount_min", "amount_max")
            )
            documents.append(
                ResearchDocument(
                    id=document_id("politician_trades", symbol, key),
                    kind="politician_trades",
                    symbol=symbol,
                    title=name,
                    body=json.dumps(row),
                    source="robinhood",
                    availability_status="assumed",
                    published_at=disclosed,
                    fetched_at=fetched,
                )
            )
        saved = self.store.save_research_documents(documents)
        result = {
            "symbol": symbol,
            "trades": len(documents),
            "saved": saved,
            "skipped_undated": undated,
        }
        self.store.audit(
            "research_documents_ingested", kind="politician_trades", **result
        )
        return result


def _disclosure_time(value: Any) -> datetime | None:
    """End of the disclosure day (UTC): the trade is known from that day on."""
    try:
        return end_of_day(str(value)[:10]) if value else None
    except ValueError:
        return None


# The most stored articles ``stored_news`` renders.
STORED_NEWS_LIMIT = 30


def stored_news(
    store: Repository, symbol: str, start_date: str, end_date: str
) -> str | None:
    """Stored articles published in [start_date, end_date], rendered; None when there are none."""
    documents = store.list_research_documents(
        normalize_symbol(symbol),
        "news",
        published=PublishedWindow(
            since=datetime.strptime(start_date, "%Y-%m-%d").replace(tzinfo=UTC),
            as_of=end_of_day(end_date),
        ),
        limit=STORED_NEWS_LIMIT,
    )
    if not documents:
        return None
    lines = [
        f"## {normalize_symbol(symbol)} News (stored), from {start_date} to {end_date}:\n"
    ]
    for doc in documents:
        lines.append(
            f"### {doc.title} (source: {doc.source}, published {doc.published_at.date().isoformat()})"
        )
        if doc.body:
            lines.append(doc.body)
        if doc.url:
            lines.append(f"Link: {doc.url}")
        lines.append("")
    return "\n".join(lines)


def stored_fundamentals(store: Repository, symbol: str, as_of_date: str) -> str | None:
    """The newest stored fundamentals snapshot fetched on or before ``as_of_date``; None if none."""
    documents = store.list_research_documents(
        normalize_symbol(symbol),
        "fundamentals",
        published=PublishedWindow(as_of=end_of_day(as_of_date)),
        limit=50,
    )
    if not documents:
        return None
    day = documents[0].fetched_at.date()
    sections = [d for d in documents if d.fetched_at.date() == day]
    header = (
        f"# Stored fundamentals for {normalize_symbol(symbol)}, as fetched on {day.isoformat()} "
        f"(the latest snapshot on or before {as_of_date})\n"
    )
    return header + "\n\n".join(
        f"## {d.title}\n{d.body}" for d in sorted(sections, key=lambda d: d.title)
    )
