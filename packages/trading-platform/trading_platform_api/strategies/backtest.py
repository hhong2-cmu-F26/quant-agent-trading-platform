from __future__ import annotations

from dataclasses import fields, asdict
from pydantic.dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, Field

from ..core.market_data import FeatureEngine, FeatureSnapshot, PriceBar
from ..core.models import BacktestRecord
from ..core.store import Repository
from .validation import diagnostics, windows
from .simulation import Book
from .fills import Costs, adjusted, split, fill
from ..trading.mandate import simulation_policy
from ..data.availability import bar_fields
from .paper import (
    PaperMetrics,
    PaperPortfolio,
    PaperTrade,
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
    costs: Costs = Costs()


class MomentumBacktestResult(BaseModel):
    validation: dict[str, Any] = Field(default_factory=dict)
    availability: dict[str, Any] = Field(default_factory=dict)
    final_mark: dict = Field(default_factory=dict)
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
        self.policy = simulation_policy()

    def _simulate(self, bars, start, end):
        cfg = self.config
        book = Book(cfg.starting_cash, cfg.costs, self.policy)
        features = None
        for i in range(start, end):
            bar = bars[i]
            today = {bar.symbol.upper(): bar}
            book.start(today)
            features = self.feature_engine.build_snapshot(
                adjusted(bars[i - cfg.lookback : i]), lookback=cfg.lookback
            )
            if not book.trades:
                order = self.strategy.propose("backtest", features)
                if order:
                    ratio = split(bar)
                    book.execute(bar, order.quantity * ratio, order.limit_price / ratio)
            book.close(today)
        return book, features

    def run(self, bars):
        cfg = self.config
        n = len(bars)
        if cfg.lookback < 2 or n < cfg.lookback:
            raise ValueError("not enough bars for backtest lookback")
        ordered = _ordered(bars)
        symbol = ordered[-1].symbol.strip().upper()
        if any(b.symbol.strip().upper() != symbol for b in bars):
            raise ValueError("all bars must have the same symbol")
        book, features = self._simulate(ordered, cfg.lookback, n)
        metrics = book.metrics()
        ratio = min(max(cfg.out_of_sample_ratio, 0), 0.9)
        cut = max(cfg.lookback, int(n * (1 - ratio)))
        hold, _ = self._simulate(ordered, cut, n)
        oos = {
            "ratio": ratio,
            "cutoff_timestamp": ordered[min(cut, n - 1)].timestamp.isoformat(),
            "bar_count": n - cut,
            "trade_count": len(hold.trades),
            "metrics": hold.metrics().model_dump(),
        }
        return MomentumBacktestResult(
            symbol=symbol,
            lookback=cfg.lookback,
            bar_count=n,
            feature_count=n - cfg.lookback,
            signal_count=len(book.trades),
            trades=book.trades,
            metrics=metrics,
            portfolio=book.portfolio,
            final_features=features,
            availability=bar_fields(ordered),
            final_mark={
                "kind": "mark",
                "price": ordered[-1].close,
                "timestamp": ordered[-1].timestamp.isoformat(),
            },
            validation=self._validate(ordered, book),
            out_of_sample=oos,
            grouped_performance=self._grouped_performance(metrics, oos, features),
        )

    def _validate(self, bars, book):
        first = self.config.lookback
        folds = []
        for a, b in windows(len(bars) - first):
            start, end = first + a, first + b
            test, _ = self._simulate(bars, start, end)
            folds.append(
                {
                    "train_end": bars[start - 1].timestamp.isoformat(),
                    "test_start": bars[start].timestamp.isoformat(),
                    "test_end": bars[end - 1].timestamp.isoformat(),
                    "return": test.metrics().return_pct / 100,
                }
            )
        samples = []
        factor = 1
        if book.trades:
            for bar in reversed(bars[first:]):
                qty = book.portfolio.positions[bars[0].symbol.upper()].quantity / factor
                f = fill(bar, ("buy", qty, None), book.costs)
                if (
                    f
                    and f.quantity == qty
                    and f.price * qty + f.fee <= self.config.starting_cash
                ):
                    samples.append((bars[-1].close * factor - f.price) * qty - f.fee)
                factor *= split(bar)
        result = diagnostics(
            book.returns(),
            (
                book.equity - self.config.starting_cash,
                (lambda rng: rng.choice(samples)) if samples else None,
            ),
            folds,
        )
        result.update(
            basis="daily_portfolio",
            round_trips=0,
            limitations=["single entry, final position marked"],
        )
        return result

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
        config=asdict(config),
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
    values = {**values, "costs": Costs.model_validate(values.get("costs", {}))}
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
