"""Entity graph (Phase K.4): how the companies the platform follows are linked.

Built in code from stored documents, read point-in-time, and given to the
fundamentals analyst as the ``get_entity_links`` tool. No model builds it, so
every link points to the document it came from.

Nodes are companies (stored symbols), sectors, industries, holders (institutions
and funds) and politicians. Edges:

* ``in_sector`` / ``in_industry``: from the latest fundamentals overview.
* ``holds``: a holder in the latest holders snapshot of a company.
* ``traded``: a politician's disclosed trade, known from its disclosure date.
* ``news``: a stored article about one company names another stored company, by
  its ticker in ``(NASDAQ: XYZ)`` or ``$XYZ`` form or by its name. A word near the
  mention (supplier, customer, partner, rival and the like) tags the link
  ``supply``, ``customer``, ``partner`` or ``competitor``; otherwise it stays
  ``mention``. The tag is a keyword match, not a reading of the article.

Only companies with stored documents are nodes, so the graph grows with the
watchlist and with what ingestion has stored.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from typing import Any

from ...core.store import PublishedWindow, Repository

DOCUMENT_KINDS = ("fundamentals", "news", "holders", "politician_trades")
# Companies the graph reads documents for, at most.
MAX_COMPANIES = 500
NEWS_DAYS = 90
MAX_NEWS_PER_COMPANY = 200
MAX_POLITICIAN_TRADES = 200
MAX_LISTED = 15

_RELATION_WORDS = {
    "supply": ("supplier", "supplies", "supply deal", "supply agreement", "sources"),
    "customer": ("customer", "client", "orders from", "buyer"),
    "partner": ("partner", "partnership", "joint venture", "collaborat"),
    "competitor": ("rival", "competitor", "competes", "competing"),
}
_NAME_SUFFIXES = re.compile(
    r"[,.]?\s+(inc|incorporated|corp|corporation|co|company|ltd|limited|plc|"
    r"holdings|group|sa|ag|nv|se|lp|llc)\.?$",
    re.IGNORECASE,
)
_SENTENCE = re.compile(r"(?<=[.!?])\s+")


@dataclass(frozen=True)
class Edge:
    source: str
    target: str
    relation: str
    document_id: str
    date: str
    detail: str = ""
    weight: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "target": self.target,
            "relation": self.relation,
            "document_id": self.document_id,
            "date": self.date,
            "detail": self.detail,
            "weight": self.weight,
        }


@dataclass
class EntityGraph:
    as_of: datetime
    nodes: dict[str, dict[str, Any]] = field(default_factory=dict)
    edges: list[Edge] = field(default_factory=list)
    truncated: bool = False

    def add_node(self, node_id: str, kind: str, label: str) -> None:
        self.nodes.setdefault(node_id, {"id": node_id, "kind": kind, "label": label})

    def edges_of(self, node_id: str, relation: str | None = None) -> list[Edge]:
        return [
            e
            for e in self.edges
            if node_id in (e.source, e.target)
            and (relation is None or e.relation == relation)
        ]

    def as_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "nodes": list(self.nodes.values()),
            "edges": [e.as_dict() for e in self.edges],
            "truncated": self.truncated,
        }


def company(symbol: str) -> str:
    return f"company:{symbol}"


def _end_of_day(day: str) -> datetime:
    parsed = datetime.strptime(day, "%Y-%m-%d").date()
    return datetime.combine(parsed, time.max, tzinfo=UTC)


def _overview_fields(text: str) -> dict[str, str]:
    fields = {}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep and key.strip() in ("Name", "Sector", "Industry") and value.strip():
            fields[key.strip()] = value.strip()
    return fields


def short_name(name: str) -> str:
    """A company name without its legal suffix: "Apple Inc." -> "Apple"."""
    name = name.strip()
    while True:
        shorter = _NAME_SUFFIXES.sub("", name).strip()
        if shorter == name:
            return name
        name = shorter


def _mention_patterns(symbol: str, name: str | None) -> list[re.Pattern]:
    ticker = re.escape(symbol)
    patterns = [
        re.compile(rf"\(\s*(?:[A-Za-z]+\s*:\s*)?{ticker}\s*\)"),
        re.compile(rf"\${ticker}\b"),
    ]
    if name:
        short = short_name(name)
        # one-word names shorter than four letters match too much ordinary text
        if len(short) >= 4:
            # case-sensitive: "Target" the company, not "price target"
            patterns.append(re.compile(rf"\b{re.escape(short)}\b"))
    return patterns


def _relation(sentence: str) -> str:
    lowered = sentence.lower()
    for relation, words in _RELATION_WORDS.items():
        if any(w in lowered for w in words):
            return relation
    return "mention"


def build_entity_graph(
    store: Repository,
    as_of: datetime | str,
    symbols: list[str] | None = None,
    focus: str | None = None,
) -> EntityGraph:
    """The graph of what the store knew by ``as_of`` (a datetime, or a YYYY-MM-DD day's end).

    ``focus`` is always kept when the company count is capped. Each kind of edge is
    added by its own step, in a fixed order, so the edge list is stable.
    """
    as_of = _end_of_day(as_of) if isinstance(as_of, str) else as_of
    graph = EntityGraph(as_of=as_of)
    symbols = _companies(graph, store, symbols, focus)
    names: dict[str, str] = {}
    for symbol in symbols:
        graph.add_node(company(symbol), "company", symbol)
        name = _add_overview(graph, store, symbol, as_of)
        if name is not None:
            names[symbol] = name
    for symbol in symbols:
        _add_holders(graph, store, symbol, as_of)
        _add_politician_trades(graph, store, symbol, as_of)
    _add_news_links(graph, store, symbols, names)
    return graph


def _companies(
    graph: EntityGraph, store: Repository, symbols: list[str] | None, focus: str | None
) -> list[str]:
    """The companies to graph: every stored symbol unless given, capped with ``focus`` kept."""
    if symbols is None:
        found: set[str] = set()
        for kind in DOCUMENT_KINDS:
            found.update(store.list_research_document_symbols(kind))
        symbols = sorted(found)
    if len(symbols) > MAX_COMPANIES:
        graph.truncated = True
        kept = [focus] if focus in symbols else []
        others = [s for s in symbols if s != focus]
        symbols = kept + others[: MAX_COMPANIES - len(kept)]
    return symbols


def _add_overview(
    graph: EntityGraph, store: Repository, symbol: str, as_of: datetime
) -> str | None:
    """Sector and industry edges from the latest overview; returns the company's name."""
    overview = next(
        (
            d
            for d in store.list_research_documents(
                symbol, "fundamentals", published=PublishedWindow(as_of=as_of), limit=20
            )
            if d.title == "overview"
        ),
        None,
    )
    if overview is None:
        return None
    fields = _overview_fields(overview.body)
    day = overview.published_at.date().isoformat()
    if "Name" in fields:
        graph.nodes[company(symbol)]["name"] = fields["Name"]
    for key, relation in (("Sector", "in_sector"), ("Industry", "in_industry")):
        if key in fields:
            node = f"{key.lower()}:{fields[key]}"
            graph.add_node(node, key.lower(), fields[key])
            graph.edges.append(Edge(company(symbol), node, relation, overview.id, day))
    return fields.get("Name")


def _add_holders(
    graph: EntityGraph, store: Repository, symbol: str, as_of: datetime
) -> None:
    """``holds`` edges from the latest holders snapshot."""
    snapshot = store.list_research_documents(
        symbol, "holders", published=PublishedWindow(as_of=as_of), limit=1
    )
    if not snapshot:
        return
    doc = snapshot[0]
    day = doc.published_at.date().isoformat()
    for row in _json_list(doc.body):
        holder = str(row.get("holder") or "").strip()
        if not holder:
            continue
        node = f"holder:{holder}"
        graph.add_node(node, "holder", holder)
        pct = row.get("pct_held")
        pct = float(pct) if isinstance(pct, int | float) else None
        detail = f"{pct * 100:.2f}% held" if pct is not None else ""
        graph.edges.append(
            Edge(node, company(symbol), "holds", doc.id, day, detail, pct)
        )


def _add_politician_trades(
    graph: EntityGraph, store: Repository, symbol: str, as_of: datetime
) -> None:
    """``traded`` edges, each known from its disclosure date."""
    for doc in store.list_research_documents(
        symbol,
        "politician_trades",
        published=PublishedWindow(as_of=as_of),
        limit=MAX_POLITICIAN_TRADES,
    ):
        row = _json_dict(doc.body)
        politician = str(row.get("politician") or doc.title).strip()
        node = f"politician:{politician}"
        graph.add_node(node, "politician", politician)
        if row.get("party") and "party" not in graph.nodes[node]:
            graph.nodes[node]["party"] = row["party"]
            graph.nodes[node]["label"] = f"{politician} ({row['party']})"
        detail = " ".join(
            str(x)
            for x in (
                row.get("type"),
                f"traded {row['traded']}" if row.get("traded") else None,
                _amount(row),
            )
            if x
        )
        graph.edges.append(
            Edge(
                node,
                company(symbol),
                "traded",
                doc.id,
                doc.published_at.date().isoformat(),
                detail,
            )
        )


def _add_news_links(
    graph: EntityGraph, store: Repository, symbols: list[str], names: dict[str, str]
) -> None:
    """``news`` edges: an article about one company that names another, once per pair,
    from news published by the graph's ``as_of``."""
    as_of = graph.as_of
    patterns = {s: _mention_patterns(s, names.get(s)) for s in symbols}
    since = as_of - timedelta(days=NEWS_DAYS)
    for symbol in symbols:
        seen: set[str] = set()
        for doc in store.list_research_documents(
            symbol,
            "news",
            published=PublishedWindow(since=since, as_of=as_of),
            limit=MAX_NEWS_PER_COMPANY,
        ):
            if doc.id not in seen:
                seen.add(doc.id)
                _link_mentions(graph, symbol, doc, patterns)


def _link_mentions(
    graph: EntityGraph,
    symbol: str,
    doc: Any,
    patterns: dict[str, list[re.Pattern]],
) -> None:
    sentences = _SENTENCE.split(f"{doc.title}. {doc.body}")
    for other, compiled in patterns.items():
        if other == symbol:
            continue
        sentence = next(
            (s for s in sentences if any(p.search(s) for p in compiled)), None
        )
        if sentence is None:
            continue
        graph.edges.append(
            Edge(
                company(symbol),
                company(other),
                "news",
                doc.id,
                doc.published_at.date().isoformat(),
                f"{_relation(sentence)}: {doc.title}",
            )
        )


def _json_list(text: str) -> list[dict[str, Any]]:
    try:
        data = json.loads(text)
    except ValueError:
        return []
    return [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []


def _json_dict(text: str) -> dict[str, Any]:
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _amount(row: dict[str, Any]) -> str | None:
    low, high = row.get("amount_min"), row.get("amount_max")
    if low is None and high is None:
        return None
    return f"${low if low is not None else '?'}-${high if high is not None else '?'}"


def _label(graph: EntityGraph, node_id: str) -> str:
    node = graph.nodes.get(node_id, {})
    label = node.get("label", node_id)
    return f"{label} ({node['name']})" if node.get("name") else label


def render_links(graph: EntityGraph, symbol: str) -> str:
    """The links of one company, as the analyst tool shows them."""
    me = company(symbol)
    day = graph.as_of.date().isoformat()
    if me not in graph.nodes:
        return (
            f"<no stored documents for {symbol}; the entity graph has no links for it>"
        )
    out = [
        f"# Entity links for {_label(graph, me)} as of {day}",
        "Built from stored documents only; each line ends with its source document's date.",
    ]
    groups: dict[str, list[str]] = defaultdict(list)
    groups.update(_peer_groups(graph, me))
    for edge in _top(graph.edges_of(me, "holds"), key=lambda e: e.weight or 0.0):
        line = _with_also(graph, edge, "holds", edge.detail or "holder")
        groups["Top holders"].append(f"{line} (snapshot {edge.date})")
    for edge in _top(graph.edges_of(me, "traded"), key=lambda e: e.date):
        line = _with_also(graph, edge, "traded", edge.detail)
        groups["Politician trades"].append(f"{line} (disclosed {edge.date})")
    news = _news_lines(graph, me)
    if news:
        groups[f"News links (last {NEWS_DAYS} days)"] = news

    if not groups:
        out.append("No links found in the stored documents.")
    for heading, lines in groups.items():
        out += ["", f"## {heading}"] + [f"- {line}" for line in lines]
    if graph.truncated:
        out.append(f"\n<only the first {MAX_COMPANIES} followed companies were read>")
    return "\n".join(out)


def _peer_groups(graph: EntityGraph, me: str) -> dict[str, list[str]]:
    """The followed companies that share the company's sector and industry."""
    groups: dict[str, list[str]] = {}
    for edge in graph.edges_of(me):
        if edge.relation not in ("in_sector", "in_industry"):
            continue
        kind = edge.relation.removeprefix("in_")
        peers = sorted(
            _label(graph, e.source)
            for e in graph.edges_of(edge.target, edge.relation)
            if e.source != me
        )
        groups[f"{kind.title()}: {graph.nodes[edge.target]['label']}"] = [
            f"Same {kind} among followed companies: "
            + (", ".join(peers[:MAX_LISTED]) if peers else "none")
            + f" (overview {edge.date})"
        ]
    return groups


def _top(edges: list[Edge], key: Callable[[Edge], Any]) -> list[Edge]:
    return sorted(edges, key=key, reverse=True)[:MAX_LISTED]


def _with_also(graph: EntityGraph, edge: Edge, relation: str, detail: str) -> str:
    """``source: detail``, with the other companies the source has the same relation to."""
    me = edge.target
    also = sorted(
        {
            graph.nodes[e.target]["label"]
            for e in graph.edges_of(edge.source, relation)
            if e.target != me
        }
    )
    line = f"{graph.nodes[edge.source]['label']}: {detail}"
    if also:
        line += f"; also {relation} {', '.join(also[:MAX_LISTED])}"
    return line


def _news_lines(graph: EntityGraph, me: str) -> list[str]:
    news = sorted(graph.edges_of(me, "news"), key=lambda e: e.date, reverse=True)
    listed: set[tuple[str, str]] = set()
    lines = []
    for edge in news:
        if len(listed) >= MAX_LISTED * 2:
            break
        other = edge.target if edge.source == me else edge.source
        relation, _, title = edge.detail.partition(": ")
        if (other, title) in listed:
            continue  # one story stored under both companies
        listed.add((other, title))
        lines.append(f"{_label(graph, other)} [{relation}]: {title} ({edge.date})")
    return lines


def entity_links(store: Repository, symbol: str, as_of: datetime | str) -> str:
    symbol = symbol.strip().upper()
    return render_links(build_entity_graph(store, as_of, focus=symbol), symbol)
