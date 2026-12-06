import pytest

from trading_platform_api.models import DecisionOutcome
from trading_platform_api.research.evaluation import iter_grid, summarize
from trading_platform_api.scoring import StrategyScorer
from trading_platform_api.models import BacktestRecord


def outcome(day, rating, raw, alpha, symbol="AAPL"):
    return DecisionOutcome(research_run_id=f"r{day}{symbol}", symbol=symbol, trade_date=f"2025-01-{day:02d}",
                           rating=rating, benchmark="SPY", holding_days=5, raw_return=raw,
                           benchmark_return=raw - alpha, alpha_return=alpha, resolution_date="2025-02-01")


def test_grid_skips_weekends_and_stops_at_today():
    assert iter_grid("2025-01-03", "2025-01-08") == ["2025-01-03", "2025-01-06", "2025-01-07", "2025-01-08"]
    assert iter_grid("2025-01-01", "2025-01-31", every_n_days=7, today="2025-01-15") == [
        "2025-01-01", "2025-01-08", "2025-01-15"]
    with pytest.raises(ValueError):
        iter_grid("2025-01-08", "2025-01-01")
    with pytest.raises(ValueError):
        iter_grid("2025-01-01", "2025-01-02", every_n_days=0)


def test_summary_scores_ratings_and_builds_long_only_curve():
    summary = summarize([
        outcome(2, "Buy", 0.10, 0.08),
        outcome(3, "Overweight", -0.10, -0.05),
        outcome(6, "Sell", -0.04, -0.03),
        outcome(7, "Hold", 0.02, 0.01),
    ])
    assert summary["by_rating"]["Buy"] == {"count": 1, "hit_rate": 1.0, "mean_alpha": 0.08}
    assert summary["by_rating"]["Hold"]["hit_rate"] is None
    assert summary["directional_hit_rate"] == pytest.approx(2 / 3)
    assert summary["trade_count"] == 2
    assert summary["return_pct"] == pytest.approx((1.10 * 0.95 - 1) * 100)
    assert summary["max_drawdown_pct"] == pytest.approx(5.0)


def test_summary_feeds_strategy_scorer():
    metrics = summarize([outcome(2, "Buy", 0.05, 0.02)])
    card = StrategyScorer().score([BacktestRecord(strategy_id="llm_multi_agent_v1", symbol="AAPL", metrics=metrics)])[0]
    assert card.return_pct == pytest.approx(5.0) and card.trade_count == 1


def test_empty_summary():
    summary = summarize([])
    assert summary["decision_count"] == 0 and summary["directional_hit_rate"] is None and summary["return_pct"] == 0
