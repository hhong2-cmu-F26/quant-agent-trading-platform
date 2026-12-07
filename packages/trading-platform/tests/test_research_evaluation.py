import pytest

from trading_platform_api.ops.daily_review import DailyReviewService
from trading_platform_api.core.models import BacktestRecord, DecisionOutcome
from trading_platform_api.research.evals.backtest import (
    STRATEGY_ID,
    backtest_for_display,
)
from trading_platform_api.research.evals.evaluation import iter_grid, summarize
from trading_platform_api.strategies.scoring import StrategyScorer
from trading_platform_api.core.store import InMemoryStore
from builders import REQUIRED, with_defaults


def outcome(day, rating, **fields):
    f = with_defaults({"raw": REQUIRED, "alpha": REQUIRED, "symbol": "AAPL"}, fields)
    raw, alpha, symbol = f.raw, f.alpha, f.symbol
    return DecisionOutcome(
        research_run_id=f"r{day}{symbol}",
        symbol=symbol,
        trade_date=f"2025-01-{day:02d}",
        rating=rating,
        benchmark="SPY",
        holding_days=5,
        raw_return=raw,
        benchmark_return=raw - alpha,
        alpha_return=alpha,
        resolution_date="2025-02-01",
    )


def test_grid_skips_weekends_and_stops_at_today():
    assert iter_grid("2025-01-03", "2025-01-08") == [
        "2025-01-03",
        "2025-01-06",
        "2025-01-07",
        "2025-01-08",
    ]
    # New Year's Day is a holiday: that grid date moves to the next trading day.
    assert iter_grid(
        "2025-01-01", "2025-01-31", every_n_days=7, today="2025-01-15"
    ) == ["2025-01-02", "2025-01-08", "2025-01-15"]
    # A weekly grid that starts on a Saturday lands on Mondays instead of nothing.
    assert iter_grid("2025-01-04", "2025-01-20", every_n_days=7) == [
        "2025-01-06",
        "2025-01-13",
    ]
    with pytest.raises(ValueError):
        iter_grid("2025-01-08", "2025-01-01")
    with pytest.raises(ValueError):
        iter_grid("2025-01-01", "2025-01-02", every_n_days=0)


def test_summary_scores_overlapping_ratings_without_simulating_a_portfolio():
    summary = summarize(
        [
            outcome(2, "Buy", raw=0.10, alpha=0.08),
            outcome(2, "Buy", raw=0.10, alpha=0.08, symbol="MSFT"),
            outcome(3, "Overweight", raw=-0.10, alpha=-0.05),
            outcome(6, "Sell", raw=-0.04, alpha=-0.03),
            outcome(7, "Hold", raw=0.02, alpha=0.01),
        ]
    )
    assert summary["by_rating"]["Buy"] == {
        "count": 2,
        "hit_rate": 1.0,
        "mean_alpha": 0.08,
    }
    assert summary["by_rating"]["Hold"]["hit_rate"] is None
    assert summary["directional_hit_rate"] == pytest.approx(3 / 4)
    assert {"trade_count", "return_pct", "max_drawdown_pct"}.isdisjoint(summary)


def test_legacy_research_backtest_does_not_count_as_a_ranked_portfolio():
    legacy = BacktestRecord(
        strategy_id=STRATEGY_ID,
        symbol="AAPL,MSFT",
        metrics={
            "directional_hit_rate": 1.0,
            "return_pct": 21.0,
            "max_drawdown_pct": 3.0,
            "trade_count": 2,
        },
    )
    momentum = BacktestRecord(
        strategy_id="momentum",
        symbol="AAPL",
        metrics={
            "return_pct": 4.0,
            "max_drawdown_pct": 1.0,
            "trade_count": 1,
        },
    )
    ranked, research = StrategyScorer().score([legacy, momentum])
    assert ranked.rank == 1 and ranked.return_pct == 4.0
    assert research.rank is None and research.score is None
    assert (
        research.return_pct is None
        and research.trade_count is None
        and research.directional_hit_rate == 1.0
    )
    assert backtest_for_display(legacy).metrics["directional_hit_rate"] == 1.0
    assert "return_pct" not in backtest_for_display(legacy).metrics

    store = InMemoryStore()
    store.save_backtest(legacy)
    store.save_backtest(momentum)
    performance = DailyReviewService(store).generate().performance_summary
    assert performance["best_return_pct"] == performance["average_return_pct"] == 4.0
    assert performance["trade_count"] == 1 and performance["backtest_count"] == 2


def test_empty_summary():
    summary = summarize([])
    assert summary["decision_count"] == 0 and summary["directional_hit_rate"] is None
