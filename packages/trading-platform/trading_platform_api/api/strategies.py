"""Strategy routes: momentum proposals, paper replay, backtests and parameter governance."""

from __future__ import annotations

from datetime import date
from ..strategies import ranked
from ..strategies.universe import UniverseConfig, RankedConfig
from ..strategies.fills import Costs
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ..core.market_data import PriceBar
from ..core.models import StrategyParameterChange, StrategyParameterSnapshot
from ..strategies.backtest import (
    BacktestInputError,
    momentum_backtest_config,
    record_momentum_backtest,
)
from ..strategies.momentum import MomentumStrategy, MomentumStrategyConfig
from ..strategies.paper import PaperTrade
from ..strategies.scoring import StrategyScorer, StrategyScoringConfig
from . import wiring
from .errors import bad_request
from .market_data import StoredFeatureRequest

router = APIRouter()


class MomentumProposalRequest(BaseModel):
    agent_id: str
    bars: list[PriceBar]
    lookback: int = 20
    min_momentum: float = 0.03
    max_volatility: float = 0.60
    target_notional: float = 500.0


class PaperReplayRequest(BaseModel):
    trades: list[PaperTrade]
    marks: dict[str, float] = Field(default_factory=dict)


class MomentumBacktestRequest(BaseModel):
    bars: list[PriceBar]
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


class StoredMomentumBacktestRequest(BaseModel):
    symbol: str
    limit: int = 500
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


class StrategyScoringRequest(BaseModel):
    symbol: str | None = None
    limit: int = 50
    min_trades: int = 1
    drawdown_weight: float = 1.0
    rejected_trade_penalty: float = 2.0
    low_trade_penalty: float = 5.0
    out_of_sample_weight: float = 0.25
    train_holdout_gap_penalty: float = 0.5


class ParameterSnapshotRequest(BaseModel):
    strategy_id: str
    parameters: dict = Field(default_factory=dict)
    source: str = "manual"
    active: bool = False


class ParameterChangeRequest(BaseModel):
    strategy_id: str
    proposed_parameters: dict = Field(default_factory=dict)
    rationale: str = ""
    evidence: dict = Field(default_factory=dict)
    proposed_by: str | None = None


class ParameterDecisionRequest(BaseModel):
    approved_by: str | None = None
    reason: str = ""


@router.post("/strategy-parameters/snapshots", response_model=StrategyParameterSnapshot)
async def create_parameter_snapshot(
    request: ParameterSnapshotRequest,
) -> StrategyParameterSnapshot:
    try:
        return wiring.parameter_governance_service.create_snapshot(
            request.strategy_id,
            request.parameters,
            source=request.source,
            active=request.active,
        )
    except ValueError as exc:
        raise bad_request(exc) from exc


@router.get("/strategy-parameters/snapshots")
async def list_parameter_snapshots(
    strategy_id: str | None = None, active_only: bool = False, limit: int = 50
) -> dict:
    return {
        "snapshots": wiring.parameter_governance_service.list_snapshots(
            strategy_id=strategy_id, active_only=active_only, limit=limit
        )
    }


@router.get("/strategy-parameters/active/{strategy_id}")
async def get_active_parameter_snapshot(strategy_id: str):
    snapshot = wiring.parameter_governance_service.active_snapshot(strategy_id)
    if not snapshot:
        raise HTTPException(
            status_code=404, detail="active parameter snapshot not found"
        )
    return snapshot


@router.post("/strategy-parameters/changes", response_model=StrategyParameterChange)
async def propose_parameter_change(
    request: ParameterChangeRequest,
) -> StrategyParameterChange:
    try:
        return wiring.parameter_governance_service.propose(
            StrategyParameterChange(**request.model_dump())
        )
    except ValueError as exc:
        raise bad_request(exc) from exc


@router.get("/strategy-parameters/changes")
async def list_parameter_changes(
    strategy_id: str | None = None, status: str | None = None, limit: int = 50
) -> dict:
    return {
        "changes": wiring.parameter_governance_service.list_changes(
            strategy_id=strategy_id, status=status, limit=limit
        )
    }


@router.post(
    "/strategy-parameters/changes/{change_id}/approve",
    response_model=StrategyParameterChange,
)
async def approve_parameter_change(
    change_id: str, request: ParameterDecisionRequest | None = None
) -> StrategyParameterChange:
    try:
        return wiring.parameter_governance_service.approve(
            change_id, approved_by=request.approved_by if request else None
        )
    except ValueError as exc:
        raise bad_request(exc) from exc


@router.post(
    "/strategy-parameters/changes/{change_id}/reject",
    response_model=StrategyParameterChange,
)
async def reject_parameter_change(
    change_id: str, request: ParameterDecisionRequest | None = None
) -> StrategyParameterChange:
    try:
        return wiring.parameter_governance_service.reject(
            change_id,
            reason=request.reason if request else "",
            approved_by=request.approved_by if request else None,
        )
    except ValueError as exc:
        raise bad_request(exc) from exc


@router.post("/quant/momentum/proposal")
async def build_momentum_proposal(request: MomentumProposalRequest):
    try:
        features = wiring.feature_engine.build_snapshot(
            request.bars, lookback=request.lookback
        )
    except ValueError as exc:
        raise bad_request(exc) from exc

    strategy = MomentumStrategy(
        MomentumStrategyConfig(
            min_momentum=request.min_momentum,
            max_volatility=request.max_volatility,
            target_notional=request.target_notional,
        )
    )
    proposal = strategy.propose(request.agent_id, features)
    return {"features": features, "proposal": proposal}


@router.post("/quant/momentum/proposal/from-store")
async def build_stored_momentum_proposal(request: StoredFeatureRequest, agent_id: str):
    bars = wiring.repository.list_price_bars(request.symbol, limit=request.limit)
    try:
        features = wiring.feature_engine.build_snapshot(bars, lookback=request.lookback)
    except ValueError as exc:
        raise bad_request(exc) from exc

    proposal = MomentumStrategy().propose(agent_id, features)
    return {"features": features, "proposal": proposal}


@router.post("/paper/replay")
async def replay_paper_trades(request: PaperReplayRequest):
    portfolio, metrics = wiring.paper_engine.replay(request.trades, marks=request.marks)
    return {"portfolio": portfolio, "metrics": metrics}


@router.post("/backtests/momentum")
async def run_momentum_backtest(request: MomentumBacktestRequest):
    config = momentum_backtest_config(request.model_dump(exclude={"bars"}))
    try:
        return record_momentum_backtest(wiring.repository, request.bars, config)
    except BacktestInputError as exc:
        raise bad_request(exc) from exc


@router.post("/backtests/momentum/from-store")
async def run_stored_momentum_backtest(request: StoredMomentumBacktestRequest):
    bars = wiring.repository.list_price_bars(request.symbol, limit=request.limit)
    config = momentum_backtest_config(request.model_dump(exclude={"bars"}))
    try:
        return record_momentum_backtest(wiring.repository, bars, config)
    except BacktestInputError as exc:
        raise bad_request(exc) from exc


@router.post("/backtests/ranked-reviewed")
def reviewed_backtest(request: RankedConfig):
    from ..strategies.reviewed import paired

    try:
        return paired(wiring.repository, request)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/backtests/ranked-momentum")
def ranked_backtest(request: RankedConfig):
    try:
        return ranked.backtest(wiring.repository, request)
    except ValueError as exc:
        raise bad_request(exc) from exc


@router.post("/quant/ranked-momentum/shadow")
def ranked_shadow(request: UniverseConfig, day: date):
    try:
        return ranked.preview(wiring.order_workflow, request, day)
    except ValueError as exc:
        raise bad_request(exc) from exc


@router.post("/quant/ranked-momentum/paper")
def ranked_paper(request: UniverseConfig, agent_id: str, backtest_id: str):
    try:
        return ranked.propose(wiring.order_workflow, request, agent_id, backtest_id)
    except ValueError as exc:
        raise bad_request(exc) from exc


@router.get("/backtests")
async def list_backtests(symbol: str | None = None, limit: int = 50) -> dict:
    from ..research.evals.backtest import backtest_for_display

    return {
        "backtests": [
            backtest_for_display(record)
            for record in wiring.repository.list_backtests(symbol=symbol, limit=limit)
        ]
    }


@router.post("/backtests/scores")
async def score_backtests(request: StrategyScoringRequest):
    from ..broker.results import latest_realized
    from ..strategies.scoring import attach_realized

    records = wiring.repository.list_backtests(
        symbol=request.symbol, limit=request.limit
    )
    scorer = StrategyScorer(
        StrategyScoringConfig(
            min_trades=request.min_trades,
            drawdown_weight=request.drawdown_weight,
            rejected_trade_penalty=request.rejected_trade_penalty,
            low_trade_penalty=request.low_trade_penalty,
            out_of_sample_weight=request.out_of_sample_weight,
            train_holdout_gap_penalty=request.train_holdout_gap_penalty,
        )
    )
    return {
        "scores": attach_realized(
            scorer.score(records), latest_realized(wiring.repository)
        )
    }


@router.get("/backtests/{backtest_id}")
async def get_backtest(backtest_id: str):
    from ..research.evals.backtest import backtest_for_display

    record = wiring.repository.get_backtest(backtest_id)
    if not record:
        raise HTTPException(status_code=404, detail="backtest not found")
    return backtest_for_display(record)
