"""Dynamic specialists (Phase K.4): choose the analysts each research run gets.

With the research parameter ``analyst_selection`` set to ``dynamic``, a planner
on the quick model looks at a short brief of the symbol on the trade date (its
recent move and volatility, the news stored for the past week and the latest
fundamentals snapshot) and picks which of the approved analysts run and how many
tool rounds each may use. It can only narrow the approved setup: analysts outside
the approved set are dropped and tool rounds are capped at the approved number.
The planner's own call is a small added cost. When the planner fails or picks
nothing usable, the run uses the fixed setup.

Turning dynamic selection on is a research parameter change, so it needs a
golden-set eval, and that eval must beat the fixed graph's
(research/evals/golden_eval.py ``require_eval``).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import UTC, datetime, time, timedelta
from typing import Any

from pydantic import BaseModel, Field

from ..core.store import PublishedWindow, Repository
from .graph.build import ResearchGraphConfig
from .parameters import SELECTION_KEY
from .graph.structured import bind_structured, invoke_structured

NEWS_DAYS = 7
MAX_HEADLINES = 8
MAX_NEWS_COUNT = 200

ANALYST_ROLES = {
    "market": "price action and technical indicators from daily bars",
    "social": "social-media and retail sentiment",
    "news": "company and macro news",
    "fundamentals": "financial statements, valuation and earnings",
}


class AnalystPlan(BaseModel):
    """Which analysts research this symbol today, and how deep they may dig."""

    analysts: list[str] = Field(
        description="The analysts to run, chosen from the approved list only."
    )
    max_tool_rounds: int = Field(
        description="Tool rounds each analyst may use, at most the approved number."
    )
    reason: str = Field(description="Why this set fits the symbol today, briefly.")


def is_dynamic(params: dict[str, Any]) -> bool:
    return params.get(SELECTION_KEY) == "dynamic"


def _end_of_day(trade_date: str) -> datetime:
    day = datetime.strptime(trade_date, "%Y-%m-%d").date()
    return datetime.combine(day, time.max, tzinfo=UTC)


def brief(store: Repository, symbol: str, trade_date: str) -> dict[str, Any]:
    """What the planner sees, read point-in-time as of the end of ``trade_date``."""
    as_of = _end_of_day(trade_date)
    bars = store.list_price_bars(symbol, limit=21, as_of=as_of)
    move = None
    if len(bars) >= 2:
        closes = [b.close for b in bars]
        returns = [b / a - 1 for a, b in zip(closes, closes[1:]) if a]
        mean = sum(returns) / len(returns) if returns else 0.0
        vol = (
            math.sqrt(sum((r - mean) ** 2 for r in returns) / (len(returns) - 1))
            if len(returns) > 1
            else None
        )
        move = {
            "days": len(returns),
            "return_pct": round((closes[-1] / closes[0] - 1) * 100, 2)
            if closes[0]
            else None,
            "daily_volatility_pct": round(vol * 100, 2) if vol is not None else None,
            "last_close": closes[-1],
            "last_bar": bars[-1].timestamp.date().isoformat(),
        }
    news = store.list_research_documents(
        symbol,
        "news",
        published=PublishedWindow(since=as_of - timedelta(days=NEWS_DAYS), as_of=as_of),
        limit=MAX_NEWS_COUNT + 1,
    )
    fundamentals = store.list_research_documents(
        symbol, "fundamentals", published=PublishedWindow(as_of=as_of), limit=1
    )
    return {
        "symbol": symbol,
        "trade_date": trade_date,
        "price": move,
        "news_last_7_days": (
            f"over {MAX_NEWS_COUNT}" if len(news) > MAX_NEWS_COUNT else len(news)
        ),
        "headlines": [d.title for d in news[:MAX_HEADLINES]],
        "fundamentals_as_of": (
            fundamentals[0].published_at.date().isoformat() if fundamentals else None
        ),
    }


def _prompt(facts: dict[str, Any], config: ResearchGraphConfig) -> str:
    roles = "\n".join(f"- {a}: {ANALYST_ROLES.get(a, a)}" for a in config.analysts)
    return (
        "You plan the research for one stock on one day. Choose which analysts are worth "
        "running and how many tool rounds each may use. Fewer analysts and rounds cost fewer "
        "tokens; spend them where the day calls for it, for example the fundamentals analyst "
        "in an earnings week, the news analyst when headlines pile up, the market analyst "
        "after a large move. Keep at least one analyst.\n\n"
        f"Approved analysts:\n{roles}\n"
        f"Approved tool rounds per analyst: at most {config.max_tool_rounds}.\n\n"
        f"Today's brief:\n{facts}"
    )


@dataclass(frozen=True)
class PlanRequest:
    """What the planner narrows: the approved graph ``config`` for one symbol and day."""

    symbol: str
    trade_date: str
    config: ResearchGraphConfig


def plan_analysts(
    llm: Any,
    store: Repository,
    request: PlanRequest,
    *,
    callbacks: list | None = None,
) -> tuple[ResearchGraphConfig, dict[str, Any]]:
    """The config narrowed to the planner's choice, and a record of the plan.

    The record holds the approved setup, the chosen one, the planner's reason and
    any error; on an error or an empty choice the approved setup is kept.
    """
    config = request.config
    record: dict[str, Any] = {
        "mode": "dynamic",
        "approved_analysts": list(config.analysts),
        "approved_max_tool_rounds": config.max_tool_rounds,
        "analysts": list(config.analysts),
        "max_tool_rounds": config.max_tool_rounds,
        "reason": "",
        "error": None,
    }
    try:
        facts = brief(store, request.symbol, request.trade_date)
    except Exception as exc:  # noqa: BLE001 - a missing brief falls back to the fixed setup
        record["error"] = f"brief failed: {type(exc).__name__}: {exc}"
        return config, record
    record["brief"] = facts
    structured = bind_structured(llm, AnalystPlan, "Analyst Planner")
    if structured is not None and callbacks:
        structured = structured.with_config({"callbacks": callbacks})
    plan = invoke_structured(structured, _prompt(facts, config), "Analyst Planner")
    if plan is None:
        record["error"] = "the planner returned no plan; the approved setup runs"
        return config, record
    if isinstance(plan, dict):
        plan = AnalystPlan.model_validate(plan)
    chosen = [a for a in config.analysts if a in set(plan.analysts)]
    dropped = sorted(set(plan.analysts) - set(config.analysts))
    record["reason"] = plan.reason
    if dropped:
        record["dropped"] = dropped
    if not chosen:
        record["error"] = (
            "the planner chose no approved analyst; the approved setup runs"
        )
        return config, record
    rounds = max(1, min(int(plan.max_tool_rounds), config.max_tool_rounds))
    record["analysts"] = chosen
    record["max_tool_rounds"] = rounds
    return replace(config, analysts=tuple(chosen), max_tool_rounds=rounds), record
