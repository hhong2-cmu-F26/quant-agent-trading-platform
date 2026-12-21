"""Daily diagnostics only. No risk limit or order reads this report."""

from datetime import datetime, time, UTC
from itertools import combinations
from statistics import correlation, covariance, variance, mean
from math import isfinite

from .scheduler import ScheduleConfig


def drawdowns(points):
    episodes = []
    high = peak = None
    active = None
    for day, value in sorted(points.items()):
        if high is None or value >= high:
            if active:
                active.update(recovery=day.isoformat(), duration_days=(day - peak).days)
                episodes.append(active)
                active = None
            high, peak = value, day
        elif high > 0:
            depth = 1 - value / high
            if not active or depth > active["depth"]:
                active = {
                    "peak": peak.isoformat(),
                    "trough": day.isoformat(),
                    "depth": depth,
                    "recovery": None,
                }
            active["duration_days"] = (day - peak).days
    deepest = sorted(episodes, key=lambda e: -e["depth"])[:3]
    return ([active] if active else []) + deepest


def history(store, symbol, day):
    bars = store.list_price_bars(
        symbol, limit=62, as_of=datetime.combine(day, time.max, UTC)
    )
    returns = {}
    for prev, bar in zip(bars, bars[1:]):
        factor = (bar.split_ratio or 1) if bar.price_basis == "as_traded" else 1
        if (
            prev.close > 0
            and bar.close > 0
            and isfinite(bar.close)
            and isfinite(prev.close)
        ):
            returns[(prev.timestamp.date(), bar.timestamp.date())] = (
                bar.close * factor / prev.close - 1
            )
    mark = bars[-1].close if bars else 0
    return returns, mark if isfinite(mark) and mark > 0 else None


def aligned(series, symbols):
    if not symbols:
        return {}
    days = sorted(set.intersection(*(set(series[s][0]) for s in symbols)))[-60:]
    return {s: [series[s][0][d] for d in days] for s in symbols}


def contributions(series, positions):
    holdings = {p.symbol: p.quantity for p in positions if p.quantity}
    aligned_returns = aligned(series, holdings)
    if not holdings or any(
        series[s][1] is None or not isfinite(holdings[s]) or len(v) < 2
        for s, v in aligned_returns.items()
    ):
        return {}
    changes = {
        s: [r * qty * series[s][1] for r in aligned_returns[s]]
        for s, qty in holdings.items()
    }
    portfolio = [sum(row) for row in zip(*changes.values(), strict=True)]
    var = variance(portfolio)
    if not var:
        return {}
    return {s: covariance(values, portfolio) / var for s, values in changes.items()}


def regime(series, watchlist):
    pairs = []
    aligned_returns = aligned(series, watchlist)
    for a, b in combinations(aligned_returns.values(), 2):
        if len(a) < 40 or any(
            len(set(window)) < 2 for window in (a[-20:], b[-20:], a[:-20], b[:-20])
        ):
            continue
        pairs.append((correlation(a[-20:], b[-20:]), correlation(a[:-20], b[:-20])))
    if not pairs:
        return {"converging": None, "pairs": 0}
    recent, prior = map(mean, zip(*pairs, strict=True))
    return {
        "converging": recent >= 0.7 and recent - prior >= 0.15,
        "recent": recent,
        "prior": prior,
        "pairs": len(pairs),
    }


def context(store, positions, account, day):
    watchlist = set(ScheduleConfig.from_env().watchlist)
    series = {
        s: history(store, s, day)
        for s in watchlist | {p.symbol for p in positions if p.quantity}
    }
    points = {}
    reports = sorted(
        store.list_daily_reports(limit=10000), key=lambda r: r.generated_at
    )
    for report in reports:
        value = report.account_summary.get("equity")
        if report.report_date < day and value is not None and isfinite(value):
            points[report.report_date] = value
    if account and isfinite(account.equity):
        points[day] = account.equity
    return {
        "risk_contributions": contributions(series, positions),
        "drawdowns": drawdowns(points),
        "correlation": regime(series, watchlist),
        "equity_observations": len(points),
    }
