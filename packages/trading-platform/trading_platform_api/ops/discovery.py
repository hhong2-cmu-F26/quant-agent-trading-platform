"""Point-in-time US equity screen. Only the deterministic allocator selects symbols."""

import asyncio
import os
import json
from collections import defaultdict
from datetime import date, datetime, timedelta
from statistics import median, mean, pstdev
from math import isfinite
from threading import RLock

from ..core.models import LoopReport, utc_now, is_eval_run, is_backtest_run
from ..core.store import PublishedWindow
from ..core.env import env_int
from ..data.files import locked
from ..data.market_calendar import is_trading_day
from ..research.llm.budget import tokens_spent_today
from ..research.tools.entity_graph import build_entity_graph, company
from .automation import NY

WEIGHTS = dict(
    momentum=1.0,
    shock=1.0,
    event=1.0,
    attention=1.0,
    disclosure=1.0,
    related=1.0,
    growth=1.0,
)
_LOCK = RLock()


def weights(store):
    snapshots = store.list_parameter_snapshots(
        strategy_id="discovery_v1", active_only=True, limit=1
    )
    if not snapshots or not snapshots[0].approved_change_id:
        return dict(WEIGHTS)
    return validate_weights(snapshots[0].parameters)


def validate_weights(params):
    if not params or set(params) - set(WEIGHTS):
        raise ValueError("unknown or empty discovery weights")
    if any(type(v) not in (int, float) or not 0 <= v <= 2 for v in params.values()):
        raise ValueError("each discovery weight must be between zero and two")
    result = WEIGHTS | params
    if not sum(result.values()):
        raise ValueError("at least one discovery source must be enabled")
    return result


def sessions(start, end):
    return sum(
        is_trading_day(start + timedelta(days=i + 1)) for i in range((end - start).days)
    )


def percentile(values):
    ordered = sorted(values.values())
    return {
        k: min(
            0.95,
            max(
                0.05,
                (ordered.index(v) + (ordered.count(v) - 1) / 2)
                / max(1, len(ordered) - 1),
            ),
        )
        if len(ordered) > 1
        else 0.5
        for k, v in values.items()
    }


def _z(sample):
    spread = pstdev(sample[:-1])
    return (
        abs(sample[-1] - mean(sample[:-1])) / spread
        if spread
        else float(sample[-1] != sample[0]) * 3
    )


def _bars(store, symbol, now):
    day = now.astimezone(NY).date()
    return [
        b
        for b in store.list_price_bars(symbol, limit=255, as_of=now)
        if b.timestamp.date() < day
        and b.close > 0
        and all(isfinite(x) for x in (b.close, b.open, b.volume))
    ]


def _events(store, symbol, now):
    day = now.astimezone(NY).date()
    dates = []
    for d in _docs(store, symbol, "filing", now):
        when = d.published_at.astimezone(NY).date()
        if d.title in {"10-Q", "10-K", "8-K"} and sessions(when, day) <= 2:
            dates.append(d.published_at)
    calendar = sorted(
        _docs(store, symbol, "earnings", now),
        key=lambda d: d.published_at,
        reverse=True,
    )
    if calendar:
        latest = calendar[0]
        try:
            when = date.fromisoformat(latest.title)
        except ValueError:
            return max(dates, default=None)
        if day <= when <= day + timedelta(days=10) and sessions(day, when) <= 5:
            # Repeated observations of the same forecast are a single trigger.
            for prior in calendar[1:]:
                if prior.title != latest.title:
                    break
                latest = prior
            dates.append(latest.published_at)
    return max(dates, default=None)


def _docs(store, symbol, kind, now):
    return [
        d
        for d in store.list_research_documents(
            symbol, kind, PublishedWindow(as_of=now), limit=2000
        )
        if d.fetched_at <= now
    ]


def _base(store, symbol, now):
    bars = _bars(store, symbol, now)
    signals = {}
    when = _events(store, symbol, now)
    if when:
        signals["event"] = 1
    if len(bars) >= 253:
        signals["momentum"] = bars[-22].close / bars[-253].close - 1
    if len(bars) >= 22:
        gaps = [bars[i].open / bars[i - 1].close - 1 for i in range(-21, 0)]
        signals["shock"] = max(_z(gaps), _z([b.volume for b in bars[-21:]]))
        if signals["shock"] >= 2:
            when = max(when or bars[-1].timestamp, bars[-1].timestamp)
    return {
        "symbol": symbol,
        "signals": signals,
        "price": bars[-1].close if bars else None,
        "trigger": when.isoformat() if when else None,
    }


def _extra(store, row, now):
    symbol = row["symbol"]
    mentions = [
        d
        for kind in ("news", "reddit", "stocktwits")
        for d in _docs(store, symbol, kind, now)
        if d.published_at > now - timedelta(days=31)
    ]
    if mentions:
        count = sum(d.published_at > now - timedelta(days=1) for d in mentions)
        row["signals"]["attention"] = count / (1 + (len(mentions) - count) / 30)
        row["mentions"] = count
    filings = [
        d
        for key in ("politician_trades", "form4")
        for d in _docs(store, symbol, key, now)
        if d.published_at >= now - timedelta(days=10)
    ]
    if filings:
        row["signals"]["disclosure"] = len(filings)


def _growth(store, rows, now):
    sectors = defaultdict(dict)
    for row in rows:
        for doc in _docs(store, row["symbol"], "fundamentals", now):
            if doc.title != "sector_growth":
                continue
            try:
                values = json.loads(doc.body)
                growth = float(values["revenue_growth"])
                if isfinite(growth):
                    sectors[values["sector"]][row["symbol"]] = growth
                    break
            except (KeyError, TypeError, ValueError):
                continue
    for group in sectors.values():
        ranks = percentile(group)
        for row in rows:
            if row["symbol"] in ranks:
                row["signals"]["growth"] = ranks[row["symbol"]]


def _related(store, rows, now, holdings):
    triggers = [r["symbol"] for r in rows if r["symbol"] in holdings and r["trigger"]]
    if not triggers:
        return
    graph = build_entity_graph(store, now, [r["symbol"] for r in rows])
    links = set()
    for symbol in triggers:
        for edge in graph.edges_of(company(symbol)):
            if edge.relation in {"in_sector", "in_industry"}:
                links.update(
                    e.source for e in graph.edges_of(edge.target, edge.relation)
                )
            elif edge.relation != "mention":
                links.update((edge.source, edge.target))
    for row in rows:
        if company(row["symbol"]) in links and row["symbol"] not in triggers:
            row["signals"]["related"] = 1


def rank(rows, settings):
    for r in rows:
        r["ranks"] = {}
    for key in settings:
        ranks = percentile(
            {r["symbol"]: r["signals"][key] for r in rows if key in r["signals"]}
        )
        for row in rows:
            if row["symbol"] in ranks:
                row["ranks"][key] = ranks[row["symbol"]]
    for row in rows:
        row["score"] = sum(settings[k] * v for k, v in row["ranks"].items())
    rows.sort(key=lambda r: (-r["score"], r["symbol"]))
    for i, row in enumerate(rows, 1):
        row["rank"] = i


def _slots(store, runs):
    cap = env_int("TRADING_PLATFORM_DISCOVERY_MAX_SLOTS", 10)
    budget = env_int("TRADING_PLATFORM_LLM_DAILY_TOKEN_BUDGET", None)
    if budget is None:
        return cap
    tokens = [r.usage.get("total_tokens") for r in runs if r.usage.get("total_tokens")]
    cost = (
        median(tokens[:20])
        if tokens
        else env_int("TRADING_PLATFORM_DISCOVERY_INITIAL_TOKENS", 300000)
    )
    return min(cap, int(max(0, budget - tokens_spent_today(store)) // max(1, cost)))


def follow(rows, previous, day):
    top = env_int("TRADING_PLATFORM_DISCOVERY_TOP_K", 30)
    swaps = env_int("TRADING_PLATFORM_DISCOVERY_SWAPS", 5)
    hold = env_int("TRADING_PLATFORM_DISCOVERY_MIN_DAYS", 5)
    pool = [
        r["symbol"] for r in rows if r["eligible"] and not r["held"] and not r["pinned"]
    ]
    kept = [s for s in pool if s in previous][:top]
    free = top - len(kept)
    joined = [s for s in pool if s not in kept][:free]
    for symbol in pool[:top]:
        if symbol in kept + joined or not swaps:
            continue
        removable = [
            s
            for s in kept
            if s not in pool[:top]
            and sessions(date.fromisoformat(previous[s]), day) >= hold
        ]
        if removable:
            kept.remove(removable[-1])
            joined.append(symbol)
            swaps -= 1
    return {s: previous.get(s, day.isoformat()) for s in kept + joined}


def _eligible(wf, row, tradable):
    if row["symbol"] not in tradable:
        return False
    if not wf.mandate.enabled:
        return True
    from ..trading.mandate import _volume

    policy = wf.mandate.policy
    if "equity" not in policy.allowed_instruments or row["symbol"] in {
        s.upper() for s in policy.restricted_symbols
    }:
        return False
    rules = policy.universe
    if (
        not row["price"]
        or row["price"] < rules.min_price
        or row["symbol"] in {s.upper() for s in rules.excluded_symbols}
    ):
        return False
    if rules.min_average_daily_dollar_volume:
        volume = _volume(wf.store, row["symbol"], rules.lookback_days, utc_now())
        return volume is not None and volume >= rules.min_average_daily_dollar_volume
    return True


def _reason(row, followed, last, now):
    if row["held"]:
        return "holding"
    if not row["eligible"]:
        return "filtered"
    if row["pinned"]:
        return "pinned"
    if row["symbol"] not in followed:
        return "outside followed list"
    cooldown = env_int("TRADING_PLATFORM_DISCOVERY_COOLDOWN", 5)
    if (
        last
        and now - last < timedelta(days=cooldown)
        and (not row["trigger"] or datetime.fromisoformat(row["trigger"]) <= last)
    ):
        return "cooldown"
    return "ranked"


def allocate(rows, history, now, settings):
    followed, slots = settings
    last = {}
    for run in history:
        last.setdefault(run.symbol, run.created_at)
    for row in rows:
        row["reason"] = _reason(row, followed, last.get(row["symbol"]), now)
        row["selected"] = False
    pool = [r for r in rows if r["reason"] in {"holding", "pinned", "ranked"}]
    pool.sort(
        key=lambda r: (
            not r["held"],
            last.get(r["symbol"], now - timedelta(days=36500)) if r["held"] else now,
            not r["pinned"],
            r["rank"],
        )
    )
    for i, row in enumerate(pool):
        row["selected"] = i < slots
        if i >= slots:
            row["reason"] = "slot limit"
    return [r["symbol"] for r in pool[:slots]]


def _screen(wf, symbols, now, context):
    holdings, pins = context
    if wf.mandate.enabled:
        wf.mandate.check_current()
    tradable = {
        q.symbol
        for q in asyncio.run(wf.broker.get_equity_tradability(symbols))
        if q.state == "tradable"
    }
    rows = [_base(wf.store, s, now) for s in symbols]
    settings = weights(wf.store)
    rank(rows, settings)
    prelist = env_int("TRADING_PLATFORM_DISCOVERY_PRELIST_SIZE", 100)
    for row in rows:
        s = row["symbol"]
        row.update(
            held=s in holdings, pinned=s in pins, eligible=_eligible(wf, row, tradable)
        )
        if row["rank"] <= prelist or row["held"] or row["pinned"]:
            row["prelist"] = True
            _extra(wf.store, row, now)
    _growth(wf.store, rows, now)
    _related(wf.store, rows, now, holdings)
    rank(rows, settings)
    return rows


def _build(wf, config, now, previous):
    day = now.astimezone(NY).date()
    holdings = {
        p.symbol for p in asyncio.run(wf.broker.get_positions()) if p.quantity > 0
    }
    symbols = sorted(holdings | set(config.watchlist) | set(config.universe))
    rows = _screen(wf, symbols, now, (holdings, config.watchlist)) if symbols else []
    history = [
        r
        for r in wf.store.list_research_runs(limit=10000)
        if not is_eval_run(r) and not is_backtest_run(r) and r.created_at <= now
    ]
    slots = _slots(wf.store, history)
    followed = follow(rows, previous, day)
    selected = allocate(rows, history, now, (followed, slots))
    return LoopReport(
        day=day,
        data={
            "universe_size": len(rows),
            "slots": slots,
            "followed": followed,
            "selected": selected,
            "candidates": rows,
            "weights": weights(wf.store),
        },
    )


def discover(wf, config, ingestion=None):
    path = getattr(wf.store, "path", None)
    with locked(str(path) + ".discovery") if path else _LOCK:
        now = utc_now()
        day = now.astimezone(NY).date()
        prior = wf.store.loop_reports("discovery")
        if prior and prior[0].day == day:
            return prior[0].data
        if ingestion is not None:
            missing = [
                s
                for s in sorted(set(config.watchlist + config.universe))
                if not _bars(wf.store, s, now)
            ]
            if missing:
                ingestion.ingest(
                    missing,
                    end=(day - timedelta(days=1)).isoformat(),
                    lookback_days=410,
                )
        report = _build(wf, config, now, prior[0].data["followed"] if prior else {})
        wf.store.save_loop_report("discovery", report)
        wf.store.audit(
            "discovery_completed", day=day.isoformat(), selected=report.data["selected"]
        )
        return report.data
