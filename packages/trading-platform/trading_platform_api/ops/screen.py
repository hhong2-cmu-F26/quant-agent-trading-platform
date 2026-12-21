"""Five-session excess returns, rank IC and bounded discovery weight replay."""

from collections import defaultdict
from datetime import timedelta, time
from math import isfinite
from statistics import correlation, mean, pstdev

from ..core.models import StrategyParameterChange
from ..data.market_calendar import close_hour, is_trading_day
from ..strategies.parameter_governance import ParameterGovernanceService
from .automation import NY, _lock, current
from .discovery import WEIGHTS, weights


def end_day(day):
    for _ in range(5):
        day += timedelta(days=1)
        while not is_trading_day(day):
            day += timedelta(days=1)
    return day


def _return(store, symbol, days):
    start, end = days
    prices = {
        b.timestamp.date(): b.close
        for b in store.list_price_bars(symbol, limit=None)
        if b.timestamp.date() in days and isfinite(b.close) and b.close > 0
    }
    if start in prices and end in prices:
        return prices[end] / prices[start] - 1
    return None


def settle(store, now):
    local = now.astimezone(NY)
    for report in store.loop_reports("discovery"):
        end = end_day(report.day)
        if end > local.date() or (
            end == local.date() and local.time() < time(close_hour(end))
        ):
            continue
        todo = [r for r in report.data["candidates"] if "alpha" not in r]
        if not todo:
            continue
        baseline = _return(store, "SPY", (report.day, end))
        if baseline is None:
            continue
        for row in todo:
            value = _return(store, row["symbol"], (report.day, end))
            if value is not None:
                row.update(
                    alpha=value - baseline,
                    raw_return=value,
                    benchmark_return=baseline,
                    resolution=end.isoformat(),
                )
        store.save_loop_report("discovery", report)


def _ranks(values):
    ordered = sorted(values)
    return [ordered.index(v) + (ordered.count(v) + 1) / 2 for v in values]


def _ic(pairs):
    if len(pairs) < 2:
        return None
    x, y = zip(*pairs, strict=True)
    if len(set(x)) < 2 or len(set(y)) < 2:
        return None
    return correlation(_ranks(x), _ranks(y))


def stats(samples):
    ics = []
    groups = defaultdict(list)
    for pairs in samples:
        ic = _ic(pairs)
        if ic is None:
            continue
        ics.append(ic)
        ranks = _ranks([x for x, _ in pairs])
        for r, (_, alpha) in zip(ranks, pairs, strict=True):
            groups[1 + int((r - 1) * 5 / len(pairs))].append(alpha)
    return {
        "sessions": len(ics),
        "ic": mean(ics) if ics else None,
        "stability": mean(ics) / pstdev(ics) if ics and pstdev(ics) else None,
        "quintiles": {str(k): mean(v) for k, v in sorted(groups.items())},
    }


def _score(row, config):
    return sum(config[key] * v for key, v in row["ranks"].items())


def _compare(days, base, draft):
    pairs = []
    for rows in days:
        a, b = (_ic([(_score(r, c), r["alpha"]) for r in rows]) for c in (base, draft))
        if (a is None) != (b is None):
            return None
        if a is not None:
            pairs.append((a, b))
    if len(pairs) < 2:
        return None
    return {
        "sessions": len(pairs),
        "active_ic": mean(a for a, _ in pairs),
        "draft_ic": mean(b for _, b in pairs),
    }


def _draft(store, days, results):
    base = weights(store)
    reliable = [k for k in WEIGHTS if results[k]["sessions"] >= 2 and results[k]["ic"]]
    if not reliable:
        return {}
    key = max(reliable, key=lambda k: abs(results[k]["ic"]))
    draft = dict(base)
    draft[key] = round(
        min(2, max(0, base[key] + (0.1 if results[key]["ic"] > 0 else -0.1))), 4
    )
    if draft == base or not sum(draft.values()):
        return {}
    replay = _compare(days, base, draft)
    if not replay:
        return {}
    governance = ParameterGovernanceService(store)
    change = governance.propose(
        StrategyParameterChange(
            strategy_id="discovery_v1",
            proposed_parameters=draft,
            proposed_by="retro.weekly",
            rationale=f"Replay {key} weight over trailing twelve weeks",
            evidence=replay,
        )
    )
    replay.update(change_id=change.id, status="pending")
    if replay["draft_ic"] >= replay["active_ic"] and current(store).level != "manual":
        with _lock(store), governance._lock():
            if (
                store.automation_state().level != "manual"
                and weights(store) == base
                and store.get_parameter_change(change.id).proposed_parameters == draft
            ):
                governance._approve(change.id, approved_by="retro.weekly")
                replay["status"] = "applied"
    return replay


def _cohorts(store, start):
    groups = defaultdict(list)
    for o in store.list_decision_outcomes(limit=None):
        if o.trade_date < start.isoformat() or o.benchmark != "SPY":
            continue
        run = store.get_research_run(o.research_run_id)
        if run and run.selection.get("reason") in {"ranked", "pinned"}:
            groups[run.selection["reason"]].append(o.alpha_return)
    return {key: {"count": len(v), "mean_alpha": mean(v)} for key, v in groups.items()}


def review(store, now):
    settle(store, now)
    start = now.astimezone(NY).date() - timedelta(weeks=12)
    days = [
        [r for r in report.data["candidates"] if "alpha" in r]
        for report in store.loop_reports("discovery")
        if start <= report.day < now.astimezone(NY).date()
    ]
    results = {
        k: stats(
            [
                [
                    (r["ranks"].get(k, 0), r["alpha"])
                    for r in rows
                    if k in r["ranks"] or k in {"event", "related"}
                ]
                for rows in days
            ]
        )
        for k in WEIGHTS
    }
    return {
        "overall": stats([[(r["score"], r["alpha"]) for r in rows] for rows in days]),
        "sources": results,
        "research": _cohorts(store, start),
        "replay": _draft(store, days, results),
    }
