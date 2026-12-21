from __future__ import annotations

from dataclasses import dataclass, fields
from typing import Any

from pydantic import BaseModel, Field

from ..core.market_data import FeatureEngine, FeatureSnapshot, PriceBar
from ..core.models import BacktestRecord, OrderSide
from ..core.store import Repository
from .validation import momentum
from ..data.availability import bar_fields
from .paper import (
    PaperMetrics,
    PaperPortfolio,
    PaperTrade,
    PaperTradingConfig,
    PaperTradingEngine,
)
from .momentum import MomentumStrategy, MomentumStrategyConfig


@dataclass(frozen=True)
class MomentumBacktestConfig:
    lookback: int = 20
    min_momentum: float = 0.03
    max_volatility: float = 0.60
    target_notional: float = 500.0
    starting_cash: float = 100_000.0
    timeframe: str = "1d"
    trigger_kind: str = "momentum"
    risk_level: str = "standard"
    out_of_sample_ratio: float = 0.25


class MomentumBacktestResult(BaseModel):
    validation: dict[str, Any] = Field(default_factory=dict)
    availability: dict[str, Any] = Field(default_factory=dict)
    symbol: str
    lookback: int
    bar_count: int
    feature_count: int
    signal_count: int
    trades: list[PaperTrade] = Field(default_factory=list)
    metrics: PaperMetrics
    portfolio: PaperPortfolio
    final_features: FeatureSnapshot | None = None
    grouped_performance: dict[str, dict[str, dict[str, Any]]] = Field(
        default_factory=dict
    )
    out_of_sample: dict[str, Any] = Field(default_factory=dict)


class MomentumBacktestEngine:
    """Small deterministic backtest for the starter long-only momentum strategy."""

    def __init__(self, config: MomentumBacktestConfig | None = None):
        self.config = config or MomentumBacktestConfig()
        self.feature_engine = FeatureEngine()
        self.strategy = MomentumStrategy(
            MomentumStrategyConfig(
                min_momentum=self.config.min_momentum,
                max_volatility=self.config.max_volatility,
                target_notional=self.config.target_notional,
            )
        )
        self.paper = PaperTradingEngine(
            PaperTradingConfig(starting_cash=self.config.starting_cash)
        )

    def run(self, bars: list[PriceBar]) -> MomentumBacktestResult:
        if len(bars) < self.config.lookback:
            raise ValueError("not enough bars for backtest lookback")

        ordered = _ordered(bars)
        symbol = ordered[-1].symbol.strip().upper()
        if any(bar.symbol.strip().upper() != symbol for bar in ordered):
            raise ValueError("all bars must have the same symbol")

        trades: list[PaperTrade] = []
        in_position = False
        feature_count = 0
        final_features = None

        for index in range(self.config.lookback, len(ordered)):
            window = ordered[index - self.config.lookback : index]
            features = self.feature_engine.build_snapshot(
                window, lookback=self.config.lookback
            )
            feature_count += 1
            final_features = features
            if in_position:
                continue

            proposal = self.strategy.propose("backtest", features)
            if proposal is None:
                continue

            trades.append(
                PaperTrade(
                    symbol=symbol,
                    side=OrderSide.BUY,
                    quantity=proposal.quantity,
                    price=ordered[index].open,
                    timestamp=ordered[index].timestamp,
                )
            )
            in_position = True

        if in_position:
            quantity = sum(
                trade.quantity for trade in trades if trade.side == OrderSide.BUY
            )
            if quantity > 0:
                trades.append(
                    PaperTrade(
                        symbol=symbol,
                        side=OrderSide.SELL,
                        quantity=quantity,
                        price=ordered[-1].close,
                        timestamp=ordered[-1].timestamp,
                    )
                )

        portfolio, metrics = self.paper.replay(
            trades, marks={symbol: ordered[-1].close}
        )
        out_of_sample = self._out_of_sample_summary(ordered, trades, symbol)
        grouped_performance = self._grouped_performance(
            metrics, out_of_sample, final_features
        )

        return MomentumBacktestResult(
            validation=momentum(self, ordered, trades, metrics),
            availability=bar_fields(ordered),
            symbol=symbol,
            lookback=self.config.lookback,
            bar_count=len(ordered),
            feature_count=feature_count,
            signal_count=int(in_position),
            trades=trades,
            metrics=metrics,
            portfolio=portfolio,
            final_features=final_features,
            grouped_performance=grouped_performance,
            out_of_sample=out_of_sample,
        )

    def _out_of_sample_summary(
        self, bars: list[PriceBar], trades: list[PaperTrade], symbol: str
    ) -> dict[str, Any]:
        ratio = min(max(self.config.out_of_sample_ratio, 0.0), 0.9)
        cutoff_index = max(self.config.lookback, int(len(bars) * (1.0 - ratio)))
        cutoff_index = min(cutoff_index, len(bars) - 1)
        cutoff_timestamp = bars[cutoff_index].timestamp
        holdout_bars = bars[cutoff_index:]
        holdout_trades = [
            trade
            for trade in trades
            if trade.timestamp and trade.timestamp >= cutoff_timestamp
        ]

        if holdout_trades:
            _, metrics = self.paper.replay(
                holdout_trades, marks={symbol: bars[-1].close}
            )
            metric_payload = metrics.model_dump(mode="json")
        else:
            metric_payload = {
                "starting_cash": self.config.starting_cash,
                "ending_equity": self.config.starting_cash,
                "return_pct": 0.0,
                "max_drawdown_pct": 0.0,
                "trade_count": 0,
                "rejected_trade_count": 0,
                "risk_adjusted_score": 0.0,
            }

        return {
            "ratio": ratio,
            "cutoff_timestamp": cutoff_timestamp.isoformat(),
            "bar_count": len(holdout_bars),
            "trade_count": len(holdout_trades),
            "metrics": metric_payload,
        }

    def _grouped_performance(
        self,
        metrics: PaperMetrics,
        out_of_sample: dict[str, Any],
        final_features: FeatureSnapshot | None,
    ) -> dict[str, dict[str, dict[str, Any]]]:
        payload = self._summary_payload(metrics, out_of_sample)
        return {
            "timeframe": {self.config.timeframe: payload},
            "trigger_kind": {self.config.trigger_kind: payload},
            "risk_level": {self.config.risk_level: payload},
            "market_regime": {self._market_regime(final_features): payload},
        }

    def _summary_payload(
        self, metrics: PaperMetrics, out_of_sample: dict[str, Any]
    ) -> dict[str, Any]:
        oos_metrics = out_of_sample.get("metrics", {})
        return {
            "return_pct": round(metrics.return_pct, 6),
            "max_drawdown_pct": round(metrics.max_drawdown_pct, 6),
            "trade_count": metrics.trade_count,
            "rejected_trade_count": metrics.rejected_trade_count,
            "out_of_sample_return_pct": round(
                float(oos_metrics.get("return_pct", 0.0)), 6
            ),
            "out_of_sample_trade_count": int(oos_metrics.get("trade_count", 0)),
        }

    def _market_regime(self, features: FeatureSnapshot | None) -> str:
        if features is None:
            return "unknown"
        if features.realized_volatility > self.config.max_volatility:
            return "volatile"
        if features.momentum >= self.config.min_momentum:
            return "uptrend"
        if features.momentum <= -self.config.min_momentum:
            return "downtrend"
        return "range_bound"


def backtest_record_from_result(
    result: MomentumBacktestResult,
    config: MomentumBacktestConfig,
    *,
    strategy_id: str = "long_momentum_v1",
) -> BacktestRecord:
    return BacktestRecord(
        validation=result.validation,
        availability=result.availability,
        strategy_id=strategy_id,
        symbol=result.symbol,
        config={
            "lookback": config.lookback,
            "min_momentum": config.min_momentum,
            "max_volatility": config.max_volatility,
            "target_notional": config.target_notional,
            "starting_cash": config.starting_cash,
            "timeframe": config.timeframe,
            "trigger_kind": config.trigger_kind,
            "risk_level": config.risk_level,
            "out_of_sample_ratio": config.out_of_sample_ratio,
        },
        metrics={
            **result.metrics.model_dump(mode="json"),
            "out_of_sample": result.out_of_sample,
            "grouped_performance": result.grouped_performance,
        },
        result=result.model_dump(mode="json"),
    )


class BacktestInputError(ValueError):
    """The bars or config cannot be backtested."""


def momentum_backtest_config(values: dict[str, Any]) -> MomentumBacktestConfig:
    """The config named by ``values``, ignoring keys that are not config fields."""
    names = {f.name for f in fields(MomentumBacktestConfig)}
    return MomentumBacktestConfig(**{k: v for k, v in values.items() if k in names})


def record_momentum_backtest(
    store: Repository, bars: list[PriceBar], config: MomentumBacktestConfig
) -> dict[str, Any]:
    """Run the momentum backtest over ``bars``, then save and audit its record.

    Raises ``BacktestInputError`` when the bars cannot be backtested."""
    try:
        result = MomentumBacktestEngine(config).run(bars)
    except ValueError as exc:
        raise BacktestInputError(str(exc)) from exc
    record = store.save_backtest(backtest_record_from_result(result, config))
    store.audit(
        "backtest_recorded",
        backtest_id=record.id,
        symbol=record.symbol,
        strategy_id=record.strategy_id,
    )
    return {"record": record, "result": result}


def _ordered(bars):
    from math import isfinite

    ordered = sorted(bars, key=lambda bar: bar.timestamp)
    if len({b.timestamp for b in bars}) != len(bars):
        raise ValueError("duplicate bar timestamp")
    if any(not isfinite(x) or x <= 0 for bar in bars for x in (bar.open, bar.close)):
        raise ValueError("invalid open or close")
    return ordered
