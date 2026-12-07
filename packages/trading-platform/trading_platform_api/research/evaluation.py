# Adapted from TradingAgents tradingagents/backtest.py (Apache-2.0, upstream 8b22d43).
# Modified for quant-agent-trading-platform: scores DecisionOutcome records.
# See third_party/README.md.
"""Score settled research decisions by directional hit rate and alpha."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from ..data.market_calendar import is_trading_day
from ..models import DecisionOutcome

# What each rating claims will happen. Hold claims no direction.
DIRECTION = {"Buy": 1, "Overweight": 1, "Hold": 0, "Underweight": -1, "Sell": -1}
DECISION_METRICS_NOTE = (
    "Scores measure each decision against its benchmark. The replay does not simulate "
    "a portfolio or allocate capital across overlapping holding windows."
)


def iter_grid(
    start_date: str,
    end_date: str,
    every_n_days: int = 1,
    today: str | None = None,
    weekdays_only: bool = True,
) -> list[str]:
    """Analysis dates from ``start_date`` to ``end_date``, never past today."""
    try:
        start, end = (datetime.strptime(d, "%Y-%m-%d") for d in (start_date, end_date))
    except (TypeError, ValueError) as exc:
        raise ValueError("grid dates must be YYYY-MM-DD") from exc
    if every_n_days < 1:
        raise ValueError("every_n_days must be at least 1")
    if end < start:
        raise ValueError(
            f"the grid ends before it starts: {end_date} is before {start_date}"
        )
    last = min(end, datetime.strptime(today, "%Y-%m-%d")) if today else end
    dates, cursor = [], start
    while cursor <= last:
        day = cursor
        if weekdays_only:
            # A grid date on a weekend or NYSE holiday moves to the next trading day, so a
            # weekly grid that starts on a Saturday still lands on trading days.
            while not is_trading_day(day.date()) and day <= last:
                day += timedelta(days=1)
        if day <= last:
            label = day.strftime("%Y-%m-%d")
            if label not in dates:
                dates.append(label)
        cursor += timedelta(days=every_n_days)
    return dates


def summarize(outcomes: list[DecisionOutcome]) -> dict[str, Any]:
    """Report per-rating statistics and the combined directional hit rate."""
    ordered = sorted(outcomes, key=lambda o: (o.trade_date, o.symbol))
    by_rating: dict[str, dict[str, Any]] = {}
    for rating in dict.fromkeys(o.rating for o in ordered):
        alphas = [o.alpha_return for o in ordered if o.rating == rating]
        direction = DIRECTION.get(rating, 0)
        by_rating[rating] = {
            "count": len(alphas),
            "hit_rate": (sum(a * direction > 0 for a in alphas) / len(alphas))
            if direction
            else None,
            "mean_alpha": sum(alphas) / len(alphas),
        }

    directional = [o for o in ordered if DIRECTION.get(o.rating, 0)]
    hits = sum(o.alpha_return * DIRECTION[o.rating] > 0 for o in directional)

    holding = sorted({o.holding_days for o in ordered})
    return {
        "decision_count": len(ordered),
        "directional_count": len(directional),
        "directional_hit_rate": hits / len(directional) if directional else None,
        "mean_directional_alpha": (
            sum(o.alpha_return * DIRECTION[o.rating] for o in directional)
            / len(directional)
            if directional
            else None
        ),
        "by_rating": by_rating,
        "holding_days": holding,
        "notes": DECISION_METRICS_NOTE,
    }
