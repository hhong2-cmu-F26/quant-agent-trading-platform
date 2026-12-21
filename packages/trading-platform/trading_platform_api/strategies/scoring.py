from __future__ import annotations

from dataclasses import dataclass

from pydantic import BaseModel, Field

from ..core.models import BacktestRecord
from ..research.bridge.plan import STRATEGY_ID as RESEARCH_STRATEGY_ID


class StrategyScoreCard(BaseModel):
    validation: dict = Field(default_factory=dict)
    validation_status: str = "unproven"
    availability: dict = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    backtest_id: str
    strategy_id: str
    symbol: str
    total_cost: float | None = None
    turnover: float | None = None
    dividends_included: bool | None = None
    benchmarks: dict = Field(default_factory=dict)
    survivorship: str | None = None
    score: float | None = None
    rank: int | None = None
    return_pct: float | None = None
    max_drawdown_pct: float | None = None
    out_of_sample_return_pct: float | None = None
    trade_count: int | None = None
    rejected_trade_count: int | None = None
    # Set for research (LLM) backtests: share of Buy/Overweight/Underweight/Sell calls
    # that beat the benchmark in the called direction. Reported, not scored.
    directional_hit_rate: float | None = None
    # Realized at the broker for this strategy (broker_results), reported, not scored.
    broker_realized_gain: float | None = None
    broker_trade_count: int | None = None
    broker_win_rate: float | None = None
    reasons: list[str] = Field(default_factory=list)


def attach_realized(
    cards: list[StrategyScoreCard], realized: dict | None
) -> list[StrategyScoreCard]:
    """Copy each strategy's broker-realized results onto its score cards."""
    by_strategy = (realized or {}).get("by_strategy") or {}
    out = []
    for card in cards:
        found = by_strategy.get(card.strategy_id)
        out.append(
            card.model_copy(
                update={
                    "broker_realized_gain": found["realized_gain"],
                    "broker_trade_count": found["trade_count"],
                    "broker_win_rate": found["win_rate"],
                }
            )
            if found
            else card
        )
    return out


@dataclass(frozen=True)
class StrategyScoringConfig:
    min_trades: int = 1
    drawdown_weight: float = 1.0
    rejected_trade_penalty: float = 2.0
    low_trade_penalty: float = 5.0
    out_of_sample_weight: float = 0.25
    train_holdout_gap_penalty: float = 0.5


class StrategyScorer:
    """Ranks backtest records using deterministic risk-adjusted metrics."""

    def __init__(self, config: StrategyScoringConfig | None = None):
        self.config = config or StrategyScoringConfig()

    def score(self, records: list[BacktestRecord]) -> list[StrategyScoreCard]:
        cards = [
            self._score_record(record)
            for record in records
            if record.strategy_id != RESEARCH_STRATEGY_ID
        ]
        cards.sort(
            key=lambda card: (card.score, card.return_pct, -card.max_drawdown_pct),
            reverse=True,
        )
        ranked = [
            card.model_copy(update={"rank": index + 1})
            for index, card in enumerate(cards)
        ]
        scored = ranked + [
            self._research_card(record)
            for record in records
            if record.strategy_id == RESEARCH_STRATEGY_ID
        ]

        from .validation import proven

        by_id = {r.id: r for r in records}
        for card in scored:
            r = by_id[card.backtest_id]
            card.validation = r.validation
            card.warnings.extend(r.validation.get("limitations", []))
            card.availability = r.availability
            if proven(r.validation) and r.strategy_id != RESEARCH_STRATEGY_ID:
                card.validation_status = "proven"
            unknown = [k for k, v in r.availability.items() if v["status"] == "unknown"]
            if unknown or not r.availability:
                card.warnings.append(
                    "Unknown availability: " + (", ".join(unknown) or "legacy inputs")
                )
        return scored

    def _research_card(self, record: BacktestRecord) -> StrategyScoreCard:
        hit_rate = record.metrics.get("directional_hit_rate")
        reasons = ["decision_replay_has_no_portfolio_simulation"]
        failed = int(self._number(record.metrics.get("failed_count")))
        if failed:
            reasons.append(f"failed_research_runs:{failed}")
        return StrategyScoreCard(
            backtest_id=record.id,
            strategy_id=record.strategy_id,
            symbol=record.symbol,
            directional_hit_rate=self._number(hit_rate)
            if hit_rate is not None
            else None,
            reasons=reasons,
        )

    def _score_record(self, record: BacktestRecord) -> StrategyScoreCard:
        metrics = record.metrics or {}
        return_pct = self._number(metrics.get("return_pct"))
        max_drawdown_pct = max(0.0, self._number(metrics.get("max_drawdown_pct")))
        trade_count = int(self._number(metrics.get("trade_count")))
        rejected_trade_count = int(self._number(metrics.get("rejected_trade_count")))
        out_of_sample_return_pct = self._out_of_sample_return(metrics)
        reasons: list[str] = []

        score = return_pct - (max_drawdown_pct * self.config.drawdown_weight)
        if out_of_sample_return_pct is not None:
            score += out_of_sample_return_pct * self.config.out_of_sample_weight
            gap = max(0.0, return_pct - out_of_sample_return_pct)
            if gap:
                penalty = gap * self.config.train_holdout_gap_penalty
                score -= penalty
                reasons.append(f"train_holdout_gap_penalty:{penalty:.2f}")
        if rejected_trade_count:
            penalty = rejected_trade_count * self.config.rejected_trade_penalty
            score -= penalty
            reasons.append(f"rejected_trade_penalty:{penalty:.2f}")
        if trade_count < self.config.min_trades:
            score -= self.config.low_trade_penalty
            reasons.append("insufficient_trade_count")
        if max_drawdown_pct:
            reasons.append(
                f"drawdown_penalty:{max_drawdown_pct * self.config.drawdown_weight:.2f}"
            )

        return StrategyScoreCard(
            backtest_id=record.id,
            strategy_id=record.strategy_id,
            symbol=record.symbol,
            score=round(score, 6),
            total_cost=metrics.get("total_cost"),
            turnover=metrics.get("turnover"),
            dividends_included=metrics.get("dividends_included"),
            benchmarks=metrics.get("benchmarks", {}),
            survivorship=metrics.get("survivorship"),
            return_pct=return_pct,
            max_drawdown_pct=max_drawdown_pct,
            out_of_sample_return_pct=out_of_sample_return_pct,
            trade_count=trade_count,
            rejected_trade_count=rejected_trade_count,
            reasons=reasons,
        )

    def _out_of_sample_return(self, metrics: dict) -> float | None:
        out_of_sample = metrics.get("out_of_sample")
        if not isinstance(out_of_sample, dict):
            return None
        nested_metrics = out_of_sample.get("metrics")
        if not isinstance(nested_metrics, dict):
            return None
        return self._number(nested_metrics.get("return_pct"))

    def _number(self, value: object) -> float:
        if value is None:
            return 0.0
        try:
            return float(value)
        except (TypeError, ValueError):
            return 0.0
