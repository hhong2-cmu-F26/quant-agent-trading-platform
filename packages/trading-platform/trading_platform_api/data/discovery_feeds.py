"""Post-close collection. Store publication and fetch times independently."""

from datetime import date, datetime, timedelta, UTC
import json
import os
from math import isfinite

from ..core.models import ResearchDocument, utc_now
from ..core.store import document_id
from .vendors import sec_edgar


def _document(kind, symbol, key, stamp):
    return ResearchDocument(
        id=document_id(kind, symbol, key),
        kind=kind,
        symbol=symbol,
        published_at=stamp,
        availability_status="verified" if kind in {"filing", "form4"} else "assumed",
    )


def filings(symbol, include_insiders):
    cik = sec_edgar.cik_for(symbol)
    if not cik:
        return []
    data = sec_edgar._fetch_json(f"https://data.sec.gov/submissions/CIK{cik}.json")
    recent = data["filings"]["recent"]
    records = []
    for form, stamp, accession in zip(
        recent["form"],
        recent["acceptanceDateTime"],
        recent["accessionNumber"],
        strict=True,
    ):
        if form not in ("10-Q", "10-K", "8-K") and not (
            include_insiders and form == "4"
        ):
            continue
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if when.tzinfo and when >= utc_now() - timedelta(days=14):
            doc = _document(
                "form4" if form == "4" else "filing", symbol, accession, when
            )
            doc.title = form
            records.append(doc)
    return records


def growth(symbol, sector):
    if not sector:
        return []
    now = utc_now()
    tags = sec_edgar._STATEMENTS["income_statement"][0][1]
    values, _ = sec_edgar._as_of(
        sec_edgar._us_gaap_facts(symbol),
        tags,
        now.date().isoformat(),
        sec_edgar._columns("quarterly")[0],
    )
    quarterly = sorted(
        [
            (date.fromisoformat(end), v)
            for (end, index), v in values.items()
            if index == 0
        ],
        reverse=True,
    )
    if not quarterly:
        return []
    end, latest = quarterly[0]
    prior = next((v for day, v in quarterly if 350 <= (end - day).days <= 380), None)
    if not prior or not isfinite(latest / prior):
        return []
    doc = _document(
        "fundamentals", symbol, "growth:" + str(end) + ":" + str(latest), now
    )
    doc.title = "sector_growth"
    doc.body = json.dumps(
        dict(sector=sector, revenue_growth=latest / prior - 1, period=str(end))
    )
    return [doc]


def earnings(symbol, yahoo):
    now = utc_now()
    calendar = yahoo.ticker_factory(symbol).calendar or {}
    rows = []
    for upcoming in calendar.get("Earnings Date", [])[:1]:
        key = upcoming.isoformat()[:10]
        doc = _document("earnings", symbol, key + "|" + str(now.date()), now)
        doc.title = key
        rows.append(doc)
    return rows


def social(symbol, source):
    from .vendors import reddit, stocktwits

    if source == "reddit":
        posts = reddit._fetch_subreddit_rss(
            symbol,
            "+".join(reddit.DEFAULT_SUBREDDITS),
            reddit._FEED_PAGE,
            reddit.TIMEOUT_SECONDS,
            False,
        )
        if posts is None:
            raise ValueError("Reddit unavailable")
        mentions = [(reddit._posted_at(p), p["title"]) for p in posts]
    else:
        stream = stocktwits._fetch_stream(symbol)
        if not isinstance(stream, dict):
            raise ValueError("StockTwits unavailable")
        mentions = [
            (stocktwits._created_at(p), str(p["id"])) for p in stream["messages"]
        ]
    return [
        _document(source, symbol, str(stamp) + key, stamp.astimezone(UTC))
        for stamp, key in mentions
        if stamp and stamp.tzinfo
    ]


def _sources(docs, row, disabled):
    s = row["symbol"]
    if "sec_edgar" not in disabled:
        yield "sec_edgar", lambda: filings(s, row.get("prelist", False))
        if "yahoo" not in disabled:
            yield (
                "growth",
                lambda: growth(s, docs.yahoo.company_profile(s).get("sector")),
            )
    if "yahoo" not in disabled:
        yield "earnings", lambda: earnings(s, docs.yahoo)
    if not row.get("prelist"):
        return
    if "yahoo" not in disabled:
        yield "news", lambda: docs.ingest_news(s)
        yield "overview", lambda: docs.ingest_fundamentals(s)
    if "robinhood" not in disabled:
        yield "politician", lambda: docs.ingest_politician_trades(s)
    for name in ("reddit", "stocktwits"):
        if name not in disabled:
            yield name, lambda name=name: social(s, name)


def collect(docs, day):
    disabled = {
        s.strip().lower()
        for s in os.getenv("TRADING_PLATFORM_DISABLED_VENDORS", "").split(",")
    }
    report = next(
        (r for r in docs.store.loop_reports("discovery") if r.day.isoformat() == day),
        None,
    )
    failures = []
    if not report:
        return {"skipped": "no screen"}
    for row in report.data["candidates"]:
        for source, read in _sources(docs, row, disabled):
            try:
                result = read()
                if isinstance(result, list):
                    docs.store.save_research_documents(result)
            except Exception as exc:  # noqa: BLE001 - optional sources fail independently
                failures.append([row["symbol"], source, type(exc).__name__])
    return {"failed_sources": failures}
