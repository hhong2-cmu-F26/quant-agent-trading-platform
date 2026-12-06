# Adapted from TradingAgents tradingagents/backtest.py (Apache-2.0, upstream 8b22d43).
# Modified for quant-agent-trading-platform: scores DecisionOutcome records and
# adds long-only portfolio metrics in the shape StrategyScorer reads.
# See third_party/README.md.
"""Score settled research decisions: per-rating hit rates and alpha, plus a long-only
equity curve so the LLM strategy ranks beside rule-based backtests."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from ..models import DecisionOutcome

# What each rating claims will happen. Hold claims no direction.
DIRECTION = {"Buy": 1, "Overweight": 1, "Hold": 0, "Underweight": -1, "Sell": -1}
# Long-only exposure the bridge would take for each rating (fraction of target notional).
LONG_WEIGHT = {"Buy": 1.0, "Overweight": 0.5}


def iter_grid(start_date: str, end_date: str, every_n_days: int = 1, today: str | None = None,
              weekdays_only: bool = True) -> list[str]:
    """Analysis dates from ``start_date`` to ``end_date``, never past today."""
    try:
        start, end = (datetime.strptime(d, "%Y-%m-%d") for d in (start_date, end_date))
    except (TypeError, ValueError) as exc:
        raise ValueError("grid dates must be YYYY-MM-DD") from exc
    if every_n_days < 1:
        raise ValueError("every_n_days must be at least 1")
    if end < start:
        raise ValueError(f"the grid ends before it starts: {end_date} is before {start_date}")
    last = min(end, datetime.strptime(today, "%Y-%m-%d")) if today else end
    dates, cursor = [], start
    while cursor <= last:
        if not weekdays_only or cursor.weekday() < 5:
            dates.append(cursor.strftime("%Y-%m-%d"))
        cursor += timedelta(days=every_n_days)
    return dates


@dataclass
class RatingScore:
    count: int
    hit_rate: float | None
    mean_alpha: float


def summarize(outcomes: list[DecisionOutcome]) -> dict[str, Any]:
    """Per-rating scores and long-only metrics (``return_pct``, ``max_drawdown_pct``, ``trade_count``)."""
    ordered = sorted(outcomes, key=lambda o: (o.trade_date, o.symbol))
    by_rating: dict[str, dict[str, Any]] = {}
    for rating in dict.fromkeys(o.rating for o in ordered):
        alphas = [o.alpha_return for o in ordered if o.rating == rating]
        direction = DIRECTION.get(rating, 0)
        by_rating[rating] = {
            "count": len(alphas),
            "hit_rate": (sum(a * direction > 0 for a in alphas) / len(alphas)) if direction else None,
            "mean_alpha": sum(alphas) / len(alphas),
        }

    directional = [o for o in ordered if DIRECTION.get(o.rating, 0)]
    hits = sum(o.alpha_return * DIRECTION[o.rating] > 0 for o in directional)

    equity, peak, max_drawdown, trades = 1.0, 1.0, 0.0, 0
    for o in ordered:
        weight = LONG_WEIGHT.get(o.rating, 0.0)
        if not weight:
            continue
        trades += 1
        equity *= 1 + weight * o.raw_return
        peak = max(peak, equity)
        max_drawdown = max(max_drawdown, (peak - equity) / peak)

    holding = sorted({o.holding_days for o in ordered})
    return {
        "decision_count": len(ordered),
        "directional_count": len(directional),
        "directional_hit_rate": hits / len(directional) if directional else None,
        "mean_directional_alpha": (sum(o.alpha_return * DIRECTION[o.rating] for o in directional) / len(directional)
                                   if directional else None),
        "by_rating": by_rating,
        "return_pct": round((equity - 1) * 100, 4),
        "max_drawdown_pct": round(max_drawdown * 100, 4),
        "trade_count": trades,
        "rejected_trade_count": 0,
        "holding_days": holding,
        "notes": ("Long-only curve compounds each Buy (full) and Overweight (half) decision's holding-window "
                  "return in date order; overlapping windows are not netted, and one model sample per cell "
                  "makes the figures indicative rather than repeatable."),
    }
