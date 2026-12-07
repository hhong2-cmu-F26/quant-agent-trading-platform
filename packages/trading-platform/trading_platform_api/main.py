from __future__ import annotations

import asyncio
import os
from datetime import UTC, date, datetime
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from .ops.agent_os import AgentOS
from .core.auth import ApiTokenMiddleware
from .strategies.backtest import (
    MomentumBacktestConfig,
    MomentumBacktestEngine,
    backtest_record_from_result,
)
from .broker.factory import build_broker_gateway_from_env
from .trading.order_sync import BrokerOrderSyncService
from .data.ingestion import BarIngestionService
from .research.bridge.service import ResearchBridgeService
from .research.service import ResearchService
from .ops.daily_review import DailyReviewService
from .trading.execution_policy import ExecutionPolicy, ExecutionPolicyConfig
from .trading.live_safety import LiveSafetyConfig, LiveSafetyService
from .assistants.triage.incidents import IncidentService
from .core.market_data import DataQualityChecker, FeatureEngine, PriceBar
from .core.models import (
    is_eval_run,
    AccountState,
    Agent,
    AgentMessage,
    AgentTask,
    BrokerOrderSnapshot,
    DailyReviewReport,
    ObservationRecord,
    ObservationStatus,
    OrderProposalCreate,
    StrategyParameterChange,
    StrategyParameterSnapshot,
)
from .ops.observations import ObservationService
from .trading.orders import OrderWorkflow
from .core.paths import default_data_dir
from .strategies.paper import PaperTrade, PaperTradingEngine
from .strategies.parameter_governance import ParameterGovernanceService
from .trading.portfolio_sync import PortfolioSyncService
from .trading.reconciliation import ReconciliationService
from .trading.risk import PortfolioRiskEngine
from .strategies.scoring import StrategyScorer, StrategyScoringConfig
from .core.sqlite_store import SQLiteStore
from .strategies.momentum import MomentumStrategy, MomentumStrategyConfig
from .ops.worker import build_default_worker


app = FastAPI(title="Quant Agent Trading Platform API")
# Added before CORS so CORS stays outermost and preflight requests never need a token.
app.add_middleware(ApiTokenMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        origin.strip()
        for origin in os.getenv(
            "TRADING_PLATFORM_CORS_ORIGINS",
            "http://localhost:3000,http://127.0.0.1:3000",
        ).split(",")
        if origin.strip()
    ],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

DEFAULT_DB_PATH = default_data_dir() / "trading_platform.db"
repository = SQLiteStore(os.getenv("TRADING_PLATFORM_DB_PATH", str(DEFAULT_DB_PATH)))
agent_os = AgentOS(repository)
order_workflow = OrderWorkflow(
    repository,
    PortfolioRiskEngine(repository),
    build_broker_gateway_from_env(repository),
    ExecutionPolicy(ExecutionPolicyConfig.from_env()),
)
feature_engine = FeatureEngine()
quality_checker = DataQualityChecker()
bar_ingestion = BarIngestionService(repository)
paper_engine = PaperTradingEngine()
reconciliation_service = ReconciliationService(repository)
observation_service = ObservationService(repository)
portfolio_sync_service = PortfolioSyncService(repository, order_workflow.broker)
broker_order_sync_service = BrokerOrderSyncService(repository, order_workflow.broker)
daily_review_service = DailyReviewService(repository)
parameter_governance_service = ParameterGovernanceService(repository)
research_service = ResearchService(repository, ingestion=bar_ingestion)
research_bridge = ResearchBridgeService(order_workflow)
task_worker = build_default_worker(
    repository, order_workflow, bar_ingestion, research_service
)


class FeatureRequest(BaseModel):
    bars: list[PriceBar]
    lookback: int = 20


class StoredFeatureRequest(BaseModel):
    symbol: str
    lookback: int = 20
    limit: int = 200


class StoredQualityRequest(BaseModel):
    symbol: str
    limit: int = 200
    max_staleness_seconds: int | None = None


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


class PriceBarsRequest(BaseModel):
    bars: list[PriceBar]


class SymbolsRequest(BaseModel):
    symbols: list[str]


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


class StrategyScoringRequest(BaseModel):
    symbol: str | None = None
    limit: int = 50
    min_trades: int = 1
    drawdown_weight: float = 1.0
    rejected_trade_penalty: float = 2.0
    low_trade_penalty: float = 5.0
    out_of_sample_weight: float = 0.25
    train_holdout_gap_penalty: float = 0.5


class ObservationUpdateRequest(BaseModel):
    follow_up: dict = Field(default_factory=dict)
    status: ObservationStatus | None = None


class LiveSafetyRequest(BaseModel):
    max_pending_tasks: int = 100
    max_running_tasks: int = 10
    max_market_data_age_seconds: int = 86_400
    max_submitted_order_age_seconds: int = 3_600


class DailyReviewRequest(BaseModel):
    report_date: str | None = None
    notes: str = ""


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


def bad_request(exc: ValueError) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.post("/agents", response_model=Agent)
async def register_agent(agent: Agent) -> Agent:
    try:
        return agent_os.register_agent(agent)
    except ValueError as exc:
        raise bad_request(exc) from exc


@app.get("/agents")
async def list_agents() -> dict:
    return {"agents": repository.list_agents()}


@app.post("/agents/tasks", response_model=AgentTask)
async def create_task(task: AgentTask) -> AgentTask:
    try:
        return agent_os.create_task(task)
    except ValueError as exc:
        raise bad_request(exc) from exc


@app.get("/agents/tasks")
async def list_tasks(status: str | None = None, limit: int = 50) -> dict:
    return {"tasks": repository.list_tasks(status=status, limit=limit)}


@app.get("/agents/tasks/{task_id}")
async def get_task(task_id: str):
    task = repository.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="task not found")
    return task


@app.post("/agents/messages", response_model=AgentMessage)
async def send_message(message: AgentMessage) -> AgentMessage:
    try:
        return agent_os.send_message(message)
    except ValueError as exc:
        raise bad_request(exc) from exc


@app.get("/agents/messages")
async def list_messages(unread_only: bool = False, limit: int = 50) -> dict:
    return {"messages": repository.list_messages(unread_only=unread_only, limit=limit)}


@app.get("/agents/credit")
async def agent_credit(scope: str = "decisions", as_of: str | None = None) -> dict:
    """Every credit key's record: live and paper decisions, or ``scope=backtest``."""
    from .research.credit.ledger import CreditConfig, leaderboard
    from .research.parameters import active_research_parameters

    if scope not in ("decisions", "backtest"):
        raise HTTPException(
            status_code=400, detail="scope must be decisions or backtest"
        )
    if as_of is not None:
        try:
            date.fromisoformat(as_of)
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail="as_of must be YYYY-MM-DD"
            ) from exc
    params, _ = active_research_parameters(repository)
    config = CreditConfig.from_params(params)
    return {
        "mode": config.mode,
        "scope": scope,
        "as_of": as_of,
        "agents": leaderboard(repository, scope, as_of, config),
        # The tier in force per Portfolio Manager key (credit_mode size), with any pending raise.
        "tiers": {
            s.key: s.model_dump(mode="json") for s in repository.list_credit_tiers()
        },
    }


@app.get("/agents/credit/ledger")
async def agent_credit_ledger(key: str, limit: int = 200) -> dict:
    """A credit key's ledger entries, newest first."""
    from .research.credit.ledger import ledger

    return {"key": key, "entries": ledger(repository, key, max(1, min(limit, 2000)))}


class CreditTierApproval(BaseModel):
    key: str
    approved_by: str


@app.get("/agents/credit/tiers")
async def agent_credit_tiers() -> dict:
    """The tier in force for each Portfolio Manager key, and any raise awaiting approval."""
    return {
        "tiers": [s.model_dump(mode="json") for s in repository.list_credit_tiers()]
    }


@app.post("/agents/credit/tiers/approve")
async def approve_credit_tier(request: CreditTierApproval) -> dict:
    """Put a key's pending tier raise in force (it raises risk, so a person decides)."""
    from .research.credit.tiers import approve_raise

    try:
        return approve_raise(repository, request.key, request.approved_by).model_dump(
            mode="json"
        )
    except ValueError as exc:
        raise bad_request(exc) from exc


@app.post("/agents/{agent_id}/heartbeat")
async def heartbeat(agent_id: str) -> dict:
    try:
        return agent_os.heartbeat(agent_id)
    except ValueError as exc:
        raise bad_request(exc) from exc


# Declared after the literal /agents/tasks and /agents/messages routes, which it would
# otherwise capture as agent ids.
@app.get("/agents/{agent_id}")
async def get_agent(agent_id: str):
    agent = repository.get_agent(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="agent not found")
    return agent


@app.get("/agents/{agent_id}/tasks")
async def list_agent_tasks(
    agent_id: str, status: str | None = None, limit: int = 50
) -> dict:
    if not repository.get_agent(agent_id):
        raise HTTPException(status_code=404, detail="agent not found")
    return {
        "tasks": repository.list_tasks_for_agent(agent_id, status=status, limit=limit)
    }


@app.get("/agents/{agent_id}/messages")
async def list_agent_messages(
    agent_id: str, unread_only: bool = False, limit: int = 50
) -> dict:
    if not repository.get_agent(agent_id):
        raise HTTPException(status_code=404, detail="agent not found")
    return {
        "messages": repository.list_messages_for_agent(
            agent_id, unread_only=unread_only, limit=limit
        )
    }


@app.post("/worker/run-once")
async def run_worker_once(limit: int = 10):
    # Handlers call asyncio.run() for broker I/O, which cannot run on the API's
    # event loop; a worker thread gets its own.
    summary = await asyncio.to_thread(task_worker.run_once, limit)
    return {
        "processed": summary.processed,
        "succeeded": summary.succeeded,
        "failed": summary.failed,
    }


@app.post("/broker/sync-portfolio")
async def sync_portfolio():
    return await portfolio_sync_service.sync()


@app.post("/broker/sync-orders")
async def sync_broker_orders(limit: int = 50):
    return await broker_order_sync_service.sync_submitted(limit=limit)


def _oversight():
    from .broker.oversight import BrokerOversightService, OversightConfig

    return BrokerOversightService(
        repository, order_workflow.broker, OversightConfig.from_env()
    )


@app.get("/broker/approvals")
async def broker_approvals():
    """Orders waiting for the customer's approval in the broker's app, and whether approvals are on."""
    return await _oversight().approvals()


@app.post("/broker/approvals/{approval_id}/decline")
async def decline_broker_approval(approval_id: str):
    try:
        return await _oversight().decline(approval_id)
    except NotImplementedError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/broker/approvals/decline-stale")
async def decline_stale_broker_approvals():
    return await _oversight().decline_stale()


@app.get("/broker/agent-orders/unknown")
async def unknown_agent_orders():
    unknown = await _oversight().unknown_agent_orders()
    return {"supported": unknown is not None, "unknown": unknown or []}


@app.get("/broker/exits")
async def broker_exits(limit: int = 200):
    """Broker-held exits (OCO take-profit + stop-loss) recorded on filled proposals."""
    return {
        "exits": [
            {
                "proposal_id": p.id,
                "strategy_id": p.strategy_id,
                **p.protective_order.model_dump(mode="json", exclude={"raw"}),
            }
            for p in repository.list_proposals(limit=limit)
            if p.protective_order
        ]
    }


@app.post("/broker/exits/place")
async def place_broker_exits():
    return await order_workflow.protective.protect_filled()


@app.post("/broker/exits/sync")
async def sync_broker_exits():
    return await order_workflow.protective.sync()


@app.post("/orders/proposals/{proposal_id}/protect")
async def protect_proposal(proposal_id: str):
    proposal = repository.get_proposal(proposal_id)
    if not proposal:
        raise HTTPException(status_code=404, detail="proposal not found")
    if not order_workflow.protective.needs_exit(proposal):
        raise HTTPException(
            status_code=400,
            detail="only a filled buy with a protection plan and no exit yet",
        )
    return await order_workflow.protective.protect(proposal)


@app.get("/broker/realized-results")
async def broker_realized_results(
    days: int = 90, span: str = "3month", refresh: bool = False
):
    """Realized profit and loss at the broker, by strategy. ``refresh`` asks the broker again."""
    from datetime import date, timedelta

    from .broker.results import RealizedResultsService

    service = RealizedResultsService(repository, order_workflow.broker)
    if not refresh:
        latest = service.latest()
        if latest:
            return latest
    end = date.today()
    return await service.collect(end - timedelta(days=days), end, span=span)


@app.post("/live/safety-check")
async def live_safety_check(request: LiveSafetyRequest | None = None):
    config = LiveSafetyConfig(**(request.model_dump() if request else {}))
    service = LiveSafetyService(repository, order_workflow.broker, config)
    report = await service.check()
    # Errors open (or refresh) triage incidents; repeats while open share one.
    IncidentService(repository).record_safety(report)
    return report


@app.post("/orders/proposals")
async def create_order_proposal(request: OrderProposalCreate):
    try:
        return order_workflow.create_proposal(request)
    except ValueError as exc:
        raise bad_request(exc) from exc


@app.get("/orders/proposals")
async def list_order_proposals(status: str | None = None, limit: int = 50) -> dict:
    return {"proposals": repository.list_proposals(status=status, limit=limit)}


@app.get("/orders/proposals/{proposal_id}")
async def get_order_proposal(proposal_id: str):
    proposal = repository.get_proposal(proposal_id)
    if not proposal:
        raise HTTPException(status_code=404, detail="proposal not found")
    return proposal


@app.post("/orders/proposals/{proposal_id}/risk-review")
async def risk_review(proposal_id: str):
    try:
        return order_workflow.risk_review(proposal_id)
    except ValueError as exc:
        raise bad_request(exc) from exc


@app.post("/orders/proposals/{proposal_id}/protection-review")
async def protection_review(proposal_id: str):
    try:
        return order_workflow.protection_review(proposal_id)
    except ValueError as exc:
        raise bad_request(exc) from exc


@app.post("/orders/proposals/{proposal_id}/broker-review")
async def broker_review(proposal_id: str):
    try:
        return await order_workflow.broker_review(proposal_id)
    except ValueError as exc:
        raise bad_request(exc) from exc


class ExecutionApprovalRequest(BaseModel):
    approved_by: str | None = Field(default=None, max_length=100)


@app.post("/orders/proposals/{proposal_id}/approve")
async def approve(proposal_id: str, request: ExecutionApprovalRequest | None = None):
    """A person's approval, so it doesn't need TRADING_PLATFORM_ALLOW_AUTO_SUBMIT."""
    approved_by = (
        (request.approved_by if request else None) or ""
    ).strip() or "operator"
    try:
        return order_workflow.approve_for_execution(
            proposal_id, approved_by=approved_by
        )
    except ValueError as exc:
        raise bad_request(exc) from exc


@app.post("/orders/proposals/{proposal_id}/policy-review")
async def policy_review(proposal_id: str):
    try:
        return order_workflow.policy_review(proposal_id)
    except ValueError as exc:
        raise bad_request(exc) from exc


@app.post("/orders/proposals/{proposal_id}/submit")
async def submit(proposal_id: str):
    try:
        return await order_workflow.submit(proposal_id)
    except ValueError as exc:
        raise bad_request(exc) from exc


@app.post("/orders/proposals/{proposal_id}/cancel")
async def cancel_order(proposal_id: str):
    try:
        return await order_workflow.cancel(proposal_id)
    except ValueError as exc:
        raise bad_request(exc) from exc


@app.get("/audit")
async def audit_log() -> dict:
    return {"events": repository.list_audit_events()}


@app.post("/strategy-parameters/snapshots", response_model=StrategyParameterSnapshot)
async def create_parameter_snapshot(
    request: ParameterSnapshotRequest,
) -> StrategyParameterSnapshot:
    try:
        return parameter_governance_service.create_snapshot(
            request.strategy_id,
            request.parameters,
            source=request.source,
            active=request.active,
        )
    except ValueError as exc:
        raise bad_request(exc) from exc


@app.get("/strategy-parameters/snapshots")
async def list_parameter_snapshots(
    strategy_id: str | None = None, active_only: bool = False, limit: int = 50
) -> dict:
    return {
        "snapshots": parameter_governance_service.list_snapshots(
            strategy_id=strategy_id, active_only=active_only, limit=limit
        )
    }


@app.get("/strategy-parameters/active/{strategy_id}")
async def get_active_parameter_snapshot(strategy_id: str):
    snapshot = parameter_governance_service.active_snapshot(strategy_id)
    if not snapshot:
        raise HTTPException(
            status_code=404, detail="active parameter snapshot not found"
        )
    return snapshot


@app.post("/strategy-parameters/changes", response_model=StrategyParameterChange)
async def propose_parameter_change(
    request: ParameterChangeRequest,
) -> StrategyParameterChange:
    try:
        return parameter_governance_service.propose(
            request.strategy_id,
            request.proposed_parameters,
            rationale=request.rationale,
            evidence=request.evidence,
            proposed_by=request.proposed_by,
        )
    except ValueError as exc:
        raise bad_request(exc) from exc


@app.get("/strategy-parameters/changes")
async def list_parameter_changes(
    strategy_id: str | None = None, status: str | None = None, limit: int = 50
) -> dict:
    return {
        "changes": parameter_governance_service.list_changes(
            strategy_id=strategy_id, status=status, limit=limit
        )
    }


@app.post(
    "/strategy-parameters/changes/{change_id}/approve",
    response_model=StrategyParameterChange,
)
async def approve_parameter_change(
    change_id: str, request: ParameterDecisionRequest | None = None
) -> StrategyParameterChange:
    try:
        return parameter_governance_service.approve(
            change_id, approved_by=request.approved_by if request else None
        )
    except ValueError as exc:
        raise bad_request(exc) from exc


@app.post(
    "/strategy-parameters/changes/{change_id}/reject",
    response_model=StrategyParameterChange,
)
async def reject_parameter_change(
    change_id: str, request: ParameterDecisionRequest | None = None
) -> StrategyParameterChange:
    try:
        return parameter_governance_service.reject(
            change_id,
            reason=request.reason if request else "",
            approved_by=request.approved_by if request else None,
        )
    except ValueError as exc:
        raise bad_request(exc) from exc


@app.post("/reports/daily", response_model=DailyReviewReport)
async def generate_daily_report(
    request: DailyReviewRequest | None = None,
) -> DailyReviewReport:
    from datetime import date

    try:
        report_date = (
            date.fromisoformat(request.report_date)
            if request and request.report_date
            else None
        )
    except ValueError as exc:
        raise bad_request(ValueError("report_date must use YYYY-MM-DD format")) from exc
    return daily_review_service.generate(
        report_date=report_date, notes=request.notes if request else ""
    )


@app.get("/reports/daily")
async def list_daily_reports(limit: int = 50) -> dict:
    return {"reports": daily_review_service.list(limit=limit)}


@app.get("/reports/daily/{report_id}")
async def get_daily_report(report_id: str):
    report = daily_review_service.get(report_id)
    if not report:
        raise HTTPException(status_code=404, detail="daily report not found")
    return report


@app.post("/orders/reconcile")
async def reconcile_order(snapshot: BrokerOrderSnapshot):
    try:
        return reconciliation_service.reconcile_order(snapshot)
    except ValueError as exc:
        raise bad_request(exc) from exc


@app.get("/portfolio/positions")
async def list_positions() -> dict:
    return {"positions": repository.list_positions()}


@app.get("/account")
async def get_account() -> dict:
    return {"account": repository.get_account_state()}


@app.put("/account")
async def update_account(account: AccountState):
    return repository.save_account_state(account)


@app.get("/broker/orders")
async def list_broker_orders(limit: int = 50) -> dict:
    return {"broker_orders": repository.list_broker_orders(limit=limit)}


@app.post("/broker/quotes")
async def get_equity_quotes(request: SymbolsRequest):
    try:
        return {
            "quotes": await order_workflow.broker.get_equity_quotes(request.symbols)
        }
    except ValueError as exc:
        raise bad_request(exc) from exc


@app.post("/broker/tradability")
async def get_equity_tradability(request: SymbolsRequest):
    try:
        return {
            "tradability": await order_workflow.broker.get_equity_tradability(
                request.symbols
            )
        }
    except ValueError as exc:
        raise bad_request(exc) from exc


@app.get("/dashboard/summary")
async def dashboard_summary() -> dict:
    pending_tasks = repository.list_tasks(status="pending", limit=1_000)
    running_tasks = repository.list_tasks(status="running", limit=1_000)
    proposals = repository.list_proposals(limit=1_000)
    positions = repository.list_positions()
    return {
        "account": repository.get_account_state(),
        "agent_count": len(repository.list_agents()),
        "pending_task_count": len(pending_tasks),
        "running_task_count": len(running_tasks),
        "proposal_count": len(proposals),
        "backtest_count": len(repository.list_backtests(limit=1_000)),
        "observation_count": len(repository.list_observations(limit=1_000)),
        "open_position_count": len(
            [position for position in positions if abs(position.quantity) > 1e-12]
        ),
        "recent_proposals": proposals[:10],
        "positions": positions,
    }


@app.post("/observations", response_model=ObservationRecord)
async def record_observation(record: ObservationRecord) -> ObservationRecord:
    return observation_service.record(record)


@app.get("/observations")
async def list_observations(
    status: str | None = None, symbol: str | None = None, limit: int = 50
) -> dict:
    return {
        "observations": observation_service.list(
            status=status, symbol=symbol, limit=limit
        )
    }


@app.get("/observations/{observation_id}")
async def get_observation(observation_id: str):
    record = repository.get_observation(observation_id)
    if not record:
        raise HTTPException(status_code=404, detail="observation not found")
    return record


@app.patch("/observations/{observation_id}", response_model=ObservationRecord)
async def update_observation(
    observation_id: str, request: ObservationUpdateRequest
) -> ObservationRecord:
    try:
        return observation_service.update_follow_up(
            observation_id, request.follow_up, status=request.status
        )
    except ValueError as exc:
        raise bad_request(exc) from exc


@app.post("/market-data/bars")
async def save_price_bars(request: PriceBarsRequest):
    try:
        bars = repository.save_price_bars(request.bars)
    except ValueError as exc:
        raise bad_request(exc) from exc
    if bars:
        repository.audit(
            "market_data_bars_saved",
            symbol=bars[-1].symbol,
            count=len(bars),
            latest_timestamp=bars[-1].timestamp,
        )
    return {"bars": bars, "count": len(bars)}


class IngestBarsRequest(BaseModel):
    symbols: list[str]
    start: str | None = None
    end: str | None = None
    lookback_days: int = 365


@app.post("/market-data/ingest")
async def ingest_price_bars(request: IngestBarsRequest):
    try:
        return await asyncio.to_thread(
            bar_ingestion.ingest,
            request.symbols,
            request.start,
            request.end,
            request.lookback_days,
        )
    except ValueError as exc:
        raise bad_request(exc) from exc


class ResearchRequest(BaseModel):
    symbol: str
    trade_date: str | None = None
    analysts: list[str] | None = None


@app.post("/research/runs")
async def run_research(request: ResearchRequest):
    """Run the research graph synchronously (minutes with a live model); prefer the
    research.analyze worker task for scheduled use."""
    try:
        return await asyncio.to_thread(
            research_service.analyze,
            request.symbol,
            request.trade_date,
            request.analysts,
        )
    except ValueError as exc:
        raise bad_request(exc) from exc


@app.get("/research/runs")
async def list_research_runs(
    symbol: str | None = None, limit: int = 50, include_evals: bool = False
):
    """Runs without their evidence text (it can be large); fetch one run for the full text.

    Eval replay runs are left out unless ``include_evals`` is set."""
    runs = repository.list_research_runs(
        symbol=symbol, limit=limit if include_evals else 10_000
    )
    if not include_evals:
        runs = [run for run in runs if not is_eval_run(run)][:limit]
    return {
        "runs": [
            run.model_copy(
                update={
                    "evidence": [
                        {key: item.get(key) for key in ("id", "tool", "args")}
                        for item in run.evidence
                    ]
                }
            )
            for run in runs
        ]
    }


class ResearchProposeRequest(BaseModel):
    agent_id: str | None = None


@app.post("/research/runs/{run_id}/propose")
async def propose_from_research(
    run_id: str, request: ResearchProposeRequest | None = None
):
    try:
        return await asyncio.to_thread(
            research_bridge.propose,
            run_id,
            request.agent_id if request else None,
        )
    except ValueError as exc:
        raise bad_request(exc) from exc


@app.get("/research/outcomes")
async def list_decision_outcomes(symbol: str | None = None, limit: int = 100):
    return {"outcomes": repository.list_decision_outcomes(symbol=symbol, limit=limit)}


@app.get("/research/entity-graph")
async def research_entity_graph(symbol: str | None = None, as_of: str | None = None):
    """The entity graph built from stored documents known by ``as_of`` (YYYY-MM-DD, default today).

    With ``symbol``, also the links the analyst tool shows for it."""
    from .research.tools.entity_graph import build_entity_graph, render_links

    day = as_of or datetime.now(UTC).date().isoformat()
    try:
        graph = build_entity_graph(repository, day)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="as_of must be YYYY-MM-DD") from exc
    data = graph.as_dict()
    if symbol:
        data["links"] = render_links(graph, symbol.strip().upper())
    return data


def _day_param(value: str | None, name: str):
    from datetime import date

    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail=f"{name} must be YYYY-MM-DD"
        ) from exc


@app.get("/live/drill")
async def live_drill(since: str | None = None):
    """The dry-run drill judged day by day against docs/dry-run-drill.md (Phase L)."""
    from .ops.drill import judge_days

    return judge_days(repository, _day_param(since, "since"))


@app.get("/live/replies")
async def live_replies(since: str | None = None):
    """The live broker replies recorded so far, checked against what the parser expects."""
    from .broker.mcp.reply_check import report

    day = _day_param(since, "since")
    start = datetime.combine(day, datetime.min.time(), tzinfo=UTC) if day else None
    return report(repository, start)


@app.get("/live/model-checks")
async def live_model_checks(since: str | None = None):
    """Evidence-gate and tool-round figures from live-model runs (Phase L)."""
    from .ops.live_model import report

    day = _day_param(since, "since")
    start = datetime.combine(day, datetime.min.time(), tzinfo=UTC) if day else None
    return report(repository, start)


@app.get("/research/runs/{run_id}/report", response_class=PlainTextResponse)
async def research_run_report(run_id: str) -> str:
    """The run as one markdown report (complete_report.md)."""
    from .research.memory.reporting import render_report

    run = repository.get_research_run(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="research run not found")
    return render_report(run)


@app.get("/research/runs/{run_id}")
async def get_research_run(run_id: str):
    run = repository.get_research_run(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="research run not found")
    return run


class GoldenMineRequest(BaseModel):
    threshold: float = 0.02
    per_selection: int = 10


class GoldenReviewRequest(BaseModel):
    reviewed_by: str | None = None
    note: str = ""


class EvalRequest(BaseModel):
    parameters: dict[str, Any] | None = None
    change_id: str | None = None
    label: str = ""


@app.post("/research/golden/mine")
async def mine_golden(request: GoldenMineRequest | None = None):
    from .research.evals.golden import mine_golden_cases

    request = request or GoldenMineRequest()
    try:
        return mine_golden_cases(
            repository,
            threshold=request.threshold,
            per_selection=request.per_selection,
        )
    except ValueError as exc:
        raise bad_request(exc) from exc


@app.get("/research/golden")
async def list_golden_cases(status: str | None = None, limit: int = 500):
    from .research.evals.golden import case_for_display

    cases = repository.list_golden_cases(status=status, limit=limit)
    return {"cases": [case_for_display(c) for c in cases]}


@app.get("/research/golden/{case_id}")
async def get_golden_case(case_id: str):
    case = repository.get_golden_case(case_id)
    if not case:
        raise HTTPException(status_code=404, detail="golden case not found")
    return case


@app.post("/research/golden/{case_id}/approve")
async def approve_golden_case(case_id: str, request: GoldenReviewRequest | None = None):
    return _review_golden(case_id, True, request)


@app.post("/research/golden/{case_id}/reject")
async def reject_golden_case(case_id: str, request: GoldenReviewRequest | None = None):
    return _review_golden(case_id, False, request)


def _review_golden(case_id: str, approve: bool, request: GoldenReviewRequest | None):
    from .research.evals.golden import case_for_display, review_case

    request = request or GoldenReviewRequest()
    try:
        case = review_case(
            repository,
            case_id,
            approve,
            reviewed_by=request.reviewed_by,
            note=request.note,
        )
    except ValueError as exc:
        raise bad_request(exc) from exc
    return case_for_display(case)


@app.post("/research/evals")
async def run_eval(request: EvalRequest):
    """Replay the golden set synchronously (minutes with a live model); prefer the
    research.eval worker task."""
    from .research.evals.golden_eval import run_golden_eval

    try:
        return await asyncio.to_thread(
            run_golden_eval,
            research_service,
            parameters=request.parameters,
            change_id=request.change_id,
            label=request.label,
        )
    except ValueError as exc:
        raise bad_request(exc) from exc


@app.get("/research/evals")
async def list_evals(limit: int = 50, suite: str = "research"):
    """Eval runs of a suite (research or triage) without their per-case rows."""
    runs = [r for r in repository.list_eval_runs(limit=10_000) if r.suite == suite]
    return {
        "evals": [
            run.model_dump(mode="json", exclude={"cases"}) for run in runs[:limit]
        ]
    }


@app.get("/research/evals/compare")
async def compare_evals_route(base: str, candidate: str):
    from .research.evals.golden_eval import compare_evals

    left, right = repository.get_eval_run(base), repository.get_eval_run(candidate)
    if not left or not right:
        raise HTTPException(status_code=404, detail="eval run not found")
    return compare_evals(left, right)


@app.get("/research/evals/{eval_id}")
async def get_eval(eval_id: str):
    record = repository.get_eval_run(eval_id)
    if not record:
        raise HTTPException(status_code=404, detail="eval run not found")
    return record


@app.get("/strategy-parameters/changes/{change_id}/eval")
async def parameter_change_eval(change_id: str):
    """The change's golden-set eval next to the active snapshot's."""
    from .research.evals.golden_eval import approval_view

    change = repository.get_parameter_change(change_id)
    if not change:
        raise HTTPException(status_code=404, detail="parameter change not found")
    return approval_view(repository, change)


def _triage_agent():
    from .assistants.triage.agent import TriageAgent

    async def _report():
        return await LiveSafetyService(repository, order_workflow.broker).check()

    return TriageAgent(
        repository,
        lambda: research_service.llms.deep,
        max_run_seconds=research_service.settings.max_run_seconds,
        daily_token_budget=research_service.settings.daily_token_budget,
        safety_report=lambda: asyncio.run(_report()),
    )


class IncidentRequest(BaseModel):
    title: str
    description: str = ""
    diagnose: bool = True


class IncidentResolveRequest(BaseModel):
    category: str
    cause: str = ""
    resolved_by: str | None = None


@app.get("/incidents")
async def list_incidents(status: str | None = None, limit: int = 50):
    """Incidents without their evidence text; fetch one for the full diagnosis."""
    return {
        "incidents": [
            i.model_dump(mode="json", exclude={"evidence"})
            for i in repository.list_incidents(status=status, limit=limit)
        ]
    }


@app.post("/incidents")
async def open_incident(request: IncidentRequest):
    """Ask the triage agent about something that looks wrong; diagnoses it now by default."""
    try:
        incident = IncidentService(repository).on_demand(
            request.title, request.description
        )
    except ValueError as exc:
        raise bad_request(exc) from exc
    if request.diagnose:
        incident = await asyncio.to_thread(_triage_agent().diagnose, incident.id)
    return incident


@app.post("/incidents/scan")
async def scan_incidents():
    opened = IncidentService(repository).scan()
    return {"opened": [i.id for i in opened]}


@app.get("/incidents/{incident_id}")
async def get_incident(incident_id: str):
    incident = repository.get_incident(incident_id)
    if not incident:
        raise HTTPException(status_code=404, detail="incident not found")
    return incident


@app.post("/incidents/{incident_id}/diagnose")
async def diagnose_incident(incident_id: str):
    try:
        return await asyncio.to_thread(_triage_agent().diagnose, incident_id)
    except ValueError as exc:
        raise bad_request(exc) from exc


@app.post("/incidents/{incident_id}/resolve")
async def resolve_incident(incident_id: str, request: IncidentResolveRequest):
    try:
        return IncidentService(repository).resolve(
            incident_id, request.category, request.cause, request.resolved_by
        )
    except ValueError as exc:
        raise bad_request(exc) from exc


@app.get("/triage/cases")
async def list_triage_cases(status: str | None = None, limit: int = 500):
    return {
        "cases": [
            c.model_dump(mode="json", exclude={"evidence"})
            for c in repository.list_triage_cases(status=status, limit=limit)
        ]
    }


@app.post("/triage/cases/{case_id}/approve")
async def approve_triage_case(case_id: str, request: GoldenReviewRequest | None = None):
    return _review_triage(case_id, True, request)


@app.post("/triage/cases/{case_id}/reject")
async def reject_triage_case(case_id: str, request: GoldenReviewRequest | None = None):
    return _review_triage(case_id, False, request)


def _review_triage(case_id: str, approve: bool, request: GoldenReviewRequest | None):
    from .assistants.triage.evals import review_triage_case

    request = request or GoldenReviewRequest()
    try:
        case = review_triage_case(
            repository,
            case_id,
            approve,
            reviewed_by=request.reviewed_by,
            note=request.note,
        )
    except ValueError as exc:
        raise bad_request(exc) from exc
    return case.model_dump(mode="json", exclude={"evidence"})


class TriageEvalRequest(BaseModel):
    label: str = ""


@app.post("/triage/evals")
async def run_triage_eval_route(request: TriageEvalRequest | None = None):
    """Replay the approved triage cases now; prefer the triage.eval worker task."""
    from .assistants.triage.evals import run_triage_eval

    try:
        return await asyncio.to_thread(
            run_triage_eval, _triage_agent(), request.label if request else ""
        )
    except ValueError as exc:
        raise bad_request(exc) from exc


def _desk_agent():
    from .assistants.desk import DeskAgent

    return DeskAgent(
        repository,
        lambda: research_service.llms.deep,
        max_run_seconds=research_service.settings.max_run_seconds,
        daily_token_budget=research_service.settings.daily_token_budget,
    )


class DeskQuestionRequest(BaseModel):
    question: str
    asked_by: str | None = None


@app.post("/desk/questions")
async def ask_desk(request: DeskQuestionRequest):
    """Ask the desk a question; it answers from stored records with checked citations."""
    try:
        return await asyncio.to_thread(
            _desk_agent().ask, request.question, request.asked_by
        )
    except ValueError as exc:
        raise bad_request(exc) from exc


@app.get("/desk/questions")
async def list_desk_questions(limit: int = 50):
    """Questions and answers, newest first, without their evidence text."""
    return {
        "questions": [
            q.model_dump(mode="json", exclude={"evidence"})
            for q in repository.list_desk_questions(limit=limit)
        ]
    }


@app.get("/desk/questions/{question_id}")
async def get_desk_question(question_id: str):
    question = repository.get_desk_question(question_id)
    if not question:
        raise HTTPException(status_code=404, detail="desk question not found")
    return question


@app.get("/market-data/bars/{symbol}")
async def list_price_bars(symbol: str, limit: int = 200, as_of: datetime | None = None):
    return {"bars": repository.list_price_bars(symbol, limit=limit, as_of=as_of)}


@app.post("/market-data/quality")
async def check_market_data_quality(request: StoredQualityRequest):
    bars = repository.list_price_bars(request.symbol, limit=request.limit)
    max_staleness = None
    if request.max_staleness_seconds is not None:
        from datetime import timedelta

        max_staleness = timedelta(seconds=request.max_staleness_seconds)
    return quality_checker.check(
        bars,
        expected_symbol=request.symbol,
        max_staleness=max_staleness,
    )


@app.post("/quant/features")
async def build_features(request: FeatureRequest):
    try:
        return feature_engine.build_snapshot(request.bars, lookback=request.lookback)
    except ValueError as exc:
        raise bad_request(exc) from exc


@app.post("/quant/features/from-store")
async def build_stored_features(request: StoredFeatureRequest):
    bars = repository.list_price_bars(request.symbol, limit=request.limit)
    try:
        return feature_engine.build_snapshot(bars, lookback=request.lookback)
    except ValueError as exc:
        raise bad_request(exc) from exc


@app.post("/quant/momentum/proposal")
async def build_momentum_proposal(request: MomentumProposalRequest):
    try:
        features = feature_engine.build_snapshot(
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


@app.post("/quant/momentum/proposal/from-store")
async def build_stored_momentum_proposal(request: StoredFeatureRequest, agent_id: str):
    bars = repository.list_price_bars(request.symbol, limit=request.limit)
    try:
        features = feature_engine.build_snapshot(bars, lookback=request.lookback)
    except ValueError as exc:
        raise bad_request(exc) from exc

    proposal = MomentumStrategy().propose(agent_id, features)
    return {"features": features, "proposal": proposal}


@app.post("/paper/replay")
async def replay_paper_trades(request: PaperReplayRequest):
    portfolio, metrics = paper_engine.replay(request.trades, marks=request.marks)
    return {"portfolio": portfolio, "metrics": metrics}


@app.post("/backtests/momentum")
async def run_momentum_backtest(request: MomentumBacktestRequest):
    config = MomentumBacktestConfig(
        lookback=request.lookback,
        min_momentum=request.min_momentum,
        max_volatility=request.max_volatility,
        target_notional=request.target_notional,
        starting_cash=request.starting_cash,
        timeframe=request.timeframe,
        trigger_kind=request.trigger_kind,
        risk_level=request.risk_level,
        out_of_sample_ratio=request.out_of_sample_ratio,
    )
    engine = MomentumBacktestEngine(config)
    try:
        result = engine.run(request.bars)
    except ValueError as exc:
        raise bad_request(exc) from exc
    record = repository.save_backtest(backtest_record_from_result(result, config))
    repository.audit(
        "backtest_recorded",
        backtest_id=record.id,
        symbol=record.symbol,
        strategy_id=record.strategy_id,
    )
    return {"record": record, "result": result}


@app.post("/backtests/momentum/from-store")
async def run_stored_momentum_backtest(request: StoredMomentumBacktestRequest):
    bars = repository.list_price_bars(request.symbol, limit=request.limit)
    config = MomentumBacktestConfig(
        lookback=request.lookback,
        min_momentum=request.min_momentum,
        max_volatility=request.max_volatility,
        target_notional=request.target_notional,
        starting_cash=request.starting_cash,
        timeframe=request.timeframe,
        trigger_kind=request.trigger_kind,
        risk_level=request.risk_level,
        out_of_sample_ratio=request.out_of_sample_ratio,
    )
    engine = MomentumBacktestEngine(config)
    try:
        result = engine.run(bars)
    except ValueError as exc:
        raise bad_request(exc) from exc
    record = repository.save_backtest(backtest_record_from_result(result, config))
    repository.audit(
        "backtest_recorded",
        backtest_id=record.id,
        symbol=record.symbol,
        strategy_id=record.strategy_id,
    )
    return {"record": record, "result": result}


@app.get("/backtests")
async def list_backtests(symbol: str | None = None, limit: int = 50) -> dict:
    from .research.evals.backtest import backtest_for_display

    return {
        "backtests": [
            backtest_for_display(record)
            for record in repository.list_backtests(symbol=symbol, limit=limit)
        ]
    }


@app.post("/backtests/scores")
async def score_backtests(request: StrategyScoringRequest):
    records = repository.list_backtests(symbol=request.symbol, limit=request.limit)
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
    from .broker.results import latest_realized
    from .strategies.scoring import attach_realized

    return {
        "scores": attach_realized(scorer.score(records), latest_realized(repository))
    }


@app.get("/backtests/{backtest_id}")
async def get_backtest(backtest_id: str):
    from .research.evals.backtest import backtest_for_display

    record = repository.get_backtest(backtest_id)
    if not record:
        raise HTTPException(status_code=404, detail="backtest not found")
    return backtest_for_display(record)
