"""Replay the research graph over past dates and score what it would have decided.

Each grid cell is a normal ``ResearchService.analyze`` run at a historical trade date
(point-in-time data and memory apply), tagged with the backtest id. The cells are then
settled against realised returns and scored by :mod:`.evaluation`, and the result is
stored as a ``BacktestRecord`` with decision-level metrics. Nothing here proposes or
submits orders.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ...data.date_window import market_today
from ...data.symbols import normalize_symbol
from ...core.models import (
    BACKTEST_AGENT_PREFIX,
    BacktestRecord,
    ResearchRunStatus,
    new_id,
)
from ..bridge.plan import STRATEGY_ID
from .evaluation import DECISION_METRICS_NOTE, iter_grid, summarize

if TYPE_CHECKING:
    from ..service import ResearchService

MAX_CELLS = 200


def run_research_backtest(
    service: "ResearchService",
    symbols: list[str],
    start_date: str,
    end_date: str,
    every_n_days: int = 5,
    analysts: list[str] | None = None,
    max_cells: int = MAX_CELLS,
) -> BacktestRecord:
    if service.memory is None:
        raise ValueError(
            "decision memory is disabled; a research backtest needs it to settle outcomes"
        )
    symbols = list(dict.fromkeys(normalize_symbol(s) for s in symbols))
    if not symbols:
        raise ValueError("symbols must name at least one instrument")
    dates = iter_grid(start_date, end_date, every_n_days, today=market_today())
    cells = [(d, s) for d in dates for s in symbols]
    if not cells:
        raise ValueError("the grid holds no trading days")
    if len(cells) > max_cells:
        raise ValueError(
            f"the grid holds {len(cells)} runs, over the limit of {max_cells}; "
            "narrow the dates, raise every_n_days or use fewer symbols"
        )

    backtest_id = new_id("backtest")
    tag = f"{BACKTEST_AGENT_PREFIX}{backtest_id}"
    store = service.store
    store.audit(
        "research_backtest_started",
        backtest_id=backtest_id,
        symbols=symbols,
        start_date=start_date,
        end_date=end_date,
        cells=len(cells),
    )
    run_ids, failures = [], []
    # Date-major order: each cell's memory only holds lessons settled by its own date.
    for trade_date, symbol in cells:
        try:
            run = service.analyze(
                symbol, trade_date=trade_date, analysts=analysts, agent_id=tag
            )
            run_ids.append(run.id)
        except Exception as exc:  # noqa: BLE001 - one bad cell should not void the rest
            failures.append(
                {"symbol": symbol, "trade_date": trade_date, "error": str(exc)}
            )
    # Settle only this backtest's symbols, not every pending run in the store.
    for symbol in symbols:
        service.memory.settle_pending(symbol)

    runs = [store.get_research_run(i) for i in run_ids]
    completed = [r for r in runs if r and r.status == ResearchRunStatus.COMPLETED]
    # A cell saved without completing (stopped by the gate or the budget) counts as failed.
    for run in runs:
        if run is not None and run.status != ResearchRunStatus.COMPLETED:
            failures.append(
                {
                    "symbol": run.symbol,
                    "trade_date": run.trade_date,
                    "error": run.error or f"run {run.status.value}",
                }
            )
    outcomes = [o for o in (store.get_decision_outcome(r.id) for r in completed) if o]
    metrics = summarize(outcomes)
    metrics["unsettled_count"] = len(completed) - len(outcomes)
    metrics["failed_count"] = len(failures)
    record = store.save_backtest(
        BacktestRecord(
            id=backtest_id,
            strategy_id=STRATEGY_ID,
            symbol=",".join(symbols),
            config={
                "symbols": symbols,
                "start_date": start_date,
                "end_date": end_date,
                "every_n_days": every_n_days,
                "analysts": analysts or list(service.graph_config.analysts),
                "provider": service.settings.provider,
                "deep_model": service.settings.deep_model,
                "quick_model": service.settings.quick_model,
                "holding_days": service.memory.holding_days,
                "benchmark": service.memory.benchmark,
            },
            metrics=metrics,
            result={
                "research_run_ids": run_ids,
                "failures": failures,
                "decisions": [
                    {
                        "symbol": o.symbol,
                        "trade_date": o.trade_date,
                        "rating": o.rating,
                        "raw_return": o.raw_return,
                        "alpha_return": o.alpha_return,
                    }
                    for o in outcomes
                ],
            },
        )
    )
    store.audit(
        "research_backtest_completed",
        backtest_id=backtest_id,
        decisions=len(outcomes),
        failed=len(failures),
        directional_hit_rate=metrics["directional_hit_rate"],
    )
    return record


def backtest_summary(record: BacktestRecord) -> dict[str, Any]:
    keys = (
        "decision_count",
        "directional_hit_rate",
        "mean_directional_alpha",
        "unsettled_count",
        "failed_count",
    )
    return {
        "backtest_id": record.id,
        "strategy_id": record.strategy_id,
        "symbols": record.config.get("symbols"),
        **{k: record.metrics.get(k) for k in keys},
        "by_rating": record.metrics.get("by_rating"),
        "notes": DECISION_METRICS_NOTE,
    }


def backtest_for_display(record: BacktestRecord) -> BacktestRecord:
    """Drop portfolio metrics produced by earlier decision replays."""
    if record.strategy_id != STRATEGY_ID:
        return record
    portfolio_metrics = {
        "return_pct",
        "max_drawdown_pct",
        "trade_count",
        "rejected_trade_count",
    }
    metrics = {
        name: value
        for name, value in record.metrics.items()
        if name not in portfolio_metrics
    }
    return record.model_copy(
        update={"metrics": {**metrics, "notes": DECISION_METRICS_NOTE}}
    )
