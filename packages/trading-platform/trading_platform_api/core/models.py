from __future__ import annotations

from datetime import date, datetime, timezone
from enum import Enum
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


class AgentRole(str, Enum):
    USER_COPILOT = "user_copilot"
    MARKET_RESEARCH = "market_research"
    DATA_QUALITY = "data_quality"
    QUANT_RESEARCH = "quant_research"
    BACKTEST = "backtest"
    RISK = "risk"
    EXECUTION = "execution"
    MONITORING = "monitoring"


class OrderSide(str, Enum):
    BUY = "buy"
    SELL = "sell"


class OrderType(str, Enum):
    MARKET = "market"
    LIMIT = "limit"


class ProposalStatus(str, Enum):
    PROPOSED = "proposed"
    RISK_APPROVED = "risk_approved"
    RISK_REJECTED = "risk_rejected"
    BROKER_REVIEWED = "broker_reviewed"
    APPROVED_FOR_EXECUTION = "approved_for_execution"
    SUBMITTED = "submitted"
    FILLED = "filled"
    CANCELLED = "cancelled"
    FAILED = "failed"


class BrokerOrderStatus(str, Enum):
    PENDING = "pending"
    SUBMITTED = "submitted"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELLED = "cancelled"
    REJECTED = "rejected"
    FAILED = "failed"


class TradabilityState(str, Enum):
    TRADABLE = "tradable"
    NOT_TRADABLE = "not_tradable"
    UNKNOWN = "unknown"


class ObservationStatus(str, Enum):
    OBSERVING = "observing"
    PROMOTED = "promoted"
    REJECTED = "rejected"


class SafetySeverity(str, Enum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class ParameterChangeStatus(str, Enum):
    PROPOSED = "proposed"
    APPROVED = "approved"
    REJECTED = "rejected"


class Agent(BaseModel):
    id: str = Field(default_factory=lambda: new_id("agent"))
    name: str
    role: AgentRole
    created_at: datetime = Field(default_factory=utc_now)


AutomationLevel = Literal["manual", "propose", "auto"]


class LoopReport(BaseModel):
    day: date
    data: dict[str, Any]
    created_at: datetime = Field(default_factory=utc_now)


class PaperPermission(BaseModel):
    """Operator approval for a paper strategy, independent of its research parameters."""

    strategy_id: Literal["llm_multi_agent_v1"] = "llm_multi_agent_v1"
    mode: Literal["off", "paper"] = "off"
    auto_approve: bool = False
    approved_by: str | None = None
    priority: int = 0
    changed_at: datetime = Field(default_factory=utc_now)


class AutomationState(BaseModel):
    level: AutomationLevel = "manual"
    changed_at: datetime = Field(default_factory=utc_now)
    approved_by: str | None = None
    reason: str = "initial"
    breakers: list[str] = Field(default_factory=list)


class NotificationState(BaseModel):
    cursor: int = 0
    halted: bool = False
    safety_fingerprint: str | None = None
    approvals: set[str] = Field(default_factory=set)
    safety_checked_at: datetime | None = None


class WorkerHeartbeat(BaseModel):
    instance_id: str
    heartbeat_at: datetime
    stale_after_seconds: int
    reconciliation_required: bool = False
    last_reconciled_at: datetime | None = None
    recovery_error: str | None = None


class AgentTask(BaseModel):
    id: str = Field(default_factory=lambda: new_id("task"))
    agent_id: str
    kind: str
    payload: dict[str, Any] = Field(default_factory=dict)
    status: str = "pending"
    result: dict[str, Any] | None = None
    error: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    read_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None


class AgentMessage(BaseModel):
    id: str = Field(default_factory=lambda: new_id("msg"))
    agent_id: str
    kind: str
    content: str
    payload: dict[str, Any] = Field(default_factory=dict)
    read: bool = False
    created_at: datetime = Field(default_factory=utc_now)


class OrderProposalCreate(BaseModel):
    instrument: str = "equity"
    agent_id: str
    symbol: str
    side: OrderSide
    quantity: float
    order_type: OrderType = OrderType.LIMIT
    limit_price: float | None = None
    rationale: str = ""
    strategy_id: str | None = None
    protection_plan: "ProtectionPlan | None" = None
    # The research key's credit tier when credit_mode is size; "watch" needs a person.
    credit_tier: str | None = None


class RiskDecision(BaseModel):
    approved: bool
    reasons: list[str] = Field(default_factory=list)
    checks: dict[str, Any] = Field(default_factory=dict)


class BrokerReview(BaseModel):
    approved: bool
    warnings: list[str] = Field(default_factory=list)
    estimated_notional: float | None = None
    raw: dict[str, Any] = Field(default_factory=dict)


class ExecutionPolicyDecision(BaseModel):
    approved: bool
    reasons: list[str] = Field(default_factory=list)
    checks: dict[str, Any] = Field(default_factory=dict)


class ProtectionPlan(BaseModel):
    required: bool = True
    stop_loss_price: float | None = None
    take_profit_price: float | None = None
    max_loss_pct: float | None = None
    notes: str = ""


class ProtectiveOrderStatus(str, Enum):
    """A broker-held exit (one-cancels-the-other take-profit + stop-loss) for a filled entry."""

    ACTIVE = "active"
    PENDING_APPROVAL = "pending_approval"
    PARTIALLY_FILLED = "partially_filled"
    TAKE_PROFIT_FILLED = "take_profit_filled"
    STOP_LOSS_FILLED = "stop_loss_filled"
    CANCELLED = "cancelled"
    BLOCKED = "blocked"
    UNSUPPORTED = "unsupported"


class ProtectiveOrder(BaseModel):
    strategy_id: str | None = None
    broker_order_id: str | None = None
    symbol: str
    quantity: float
    take_profit_price: float
    stop_loss_price: float
    status: ProtectiveOrderStatus
    reasons: list[str] = Field(default_factory=list)
    fill_price: float | None = None
    raw: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class TradeApproval(BaseModel):
    """An order waiting for the customer to approve or decline it in the broker's app."""

    approval_id: str
    state: str = "pending"
    title: str = ""
    summary_lines: list[str] = Field(default_factory=list)
    symbol: str | None = None
    created_at: datetime | None = None
    expires_at: datetime | None = None
    raw: dict[str, Any] = Field(default_factory=dict)


class ProtectionDecision(BaseModel):
    approved: bool
    reasons: list[str] = Field(default_factory=list)
    checks: dict[str, Any] = Field(default_factory=dict)


class ExecutionReceipt(BaseModel):
    broker_order_id: str
    status: str
    raw: dict[str, Any] = Field(default_factory=dict)


class EquityQuote(BaseModel):
    symbol: str
    bid_price: float | None = None
    ask_price: float | None = None
    last_trade_price: float | None = None
    previous_close: float | None = None
    updated_at: datetime = Field(default_factory=utc_now)
    raw: dict[str, Any] = Field(default_factory=dict)


class EquityTradability(BaseModel):
    symbol: str
    state: TradabilityState = TradabilityState.UNKNOWN
    reason: str | None = None
    updated_at: datetime = Field(default_factory=utc_now)
    raw: dict[str, Any] = Field(default_factory=dict)


class BrokerOrderSnapshot(BaseModel):
    broker_order_id: str
    proposal_id: str
    symbol: str
    side: OrderSide
    status: BrokerOrderStatus
    submitted_quantity: float
    filled_quantity: float = 0.0
    average_fill_price: float | None = None
    raw: dict[str, Any] = Field(default_factory=dict)
    observed_at: datetime = Field(default_factory=utc_now)


class PortfolioPosition(BaseModel):
    symbol: str
    quantity: float = 0.0
    average_price: float = 0.0
    updated_at: datetime = Field(default_factory=utc_now)


class AccountState(BaseModel):
    buying_power: float = 0.0
    cash: float = 0.0
    equity: float = 0.0
    updated_at: datetime = Field(default_factory=utc_now)


class BacktestRecord(BaseModel):
    validation: dict[str, Any] = Field(default_factory=dict)
    availability: dict[str, Any] = Field(default_factory=dict)
    id: str = Field(default_factory=lambda: new_id("backtest"))
    strategy_id: str
    symbol: str
    config: dict[str, Any] = Field(default_factory=dict)
    metrics: dict[str, Any] = Field(default_factory=dict)
    result: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)


class ObservationRecord(BaseModel):
    id: str = Field(default_factory=lambda: new_id("observation"))
    symbol: str
    strategy_id: str
    trigger_kind: str
    timeframe: str | None = None
    risk_level: str | None = None
    rationale: str = ""
    evidence: dict[str, Any] = Field(default_factory=dict)
    follow_up: dict[str, Any] = Field(default_factory=dict)
    status: ObservationStatus = ObservationStatus.OBSERVING
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class LiveSafetyIssue(BaseModel):
    code: str
    severity: SafetySeverity
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class LiveSafetyReport(BaseModel):
    checked_at: datetime = Field(default_factory=utc_now)
    passed: bool
    issue_count: int
    issues: list[LiveSafetyIssue] = Field(default_factory=list)
    checks: dict[str, Any] = Field(default_factory=dict)


class DailyReviewReport(BaseModel):
    id: str = Field(default_factory=lambda: new_id("daily_report"))
    report_date: date
    generated_at: datetime = Field(default_factory=utc_now)
    account_summary: dict[str, Any] = Field(default_factory=dict)
    trade_summary: dict[str, Any] = Field(default_factory=dict)
    risk_summary: dict[str, Any] = Field(default_factory=dict)
    performance_summary: dict[str, Any] = Field(default_factory=dict)
    anomalies: list[str] = Field(default_factory=list)
    next_observation_focus: list[dict[str, Any]] = Field(default_factory=list)
    notes: str = ""


class StrategyParameterSnapshot(BaseModel):
    id: str = Field(default_factory=lambda: new_id("param_snapshot"))
    strategy_id: str
    parameters: dict[str, Any] = Field(default_factory=dict)
    source: str = "manual"
    active: bool = False
    created_at: datetime = Field(default_factory=utc_now)
    approved_change_id: str | None = None


class StrategyParameterChange(BaseModel):
    id: str = Field(default_factory=lambda: new_id("param_change"))
    strategy_id: str
    proposed_parameters: dict[str, Any] = Field(default_factory=dict)
    rationale: str = ""
    evidence: dict[str, Any] = Field(default_factory=dict)
    status: ParameterChangeStatus = ParameterChangeStatus.PROPOSED
    proposed_by: str | None = None
    approved_by: str | None = None
    rejection_reason: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    approved_snapshot_id: str | None = None


class OrderProposal(BaseModel):
    cross_strategies: list[str] = Field(default_factory=list)
    instrument: str = "equity"
    id: str = Field(default_factory=lambda: new_id("proposal"))
    agent_id: str
    symbol: str
    side: OrderSide
    quantity: float
    order_type: OrderType
    limit_price: float | None = None
    rationale: str = ""
    strategy_id: str | None = None
    protection_plan: ProtectionPlan | None = None
    credit_tier: str | None = None
    status: ProposalStatus = ProposalStatus.PROPOSED
    risk: RiskDecision | None = None
    protection: ProtectionDecision | None = None
    broker_review: BrokerReview | None = None
    broker_reviewed_at: datetime | None = None
    execution_policy: ExecutionPolicyDecision | None = None
    execution: ExecutionReceipt | None = None
    # Set internally by the bridge and automatic reservation, never by a proposal request.
    research_run_id: str | None = None
    automatic_notional: float | None = None
    # Stable order timestamp, also reserves capacity before broker I/O.
    dispatch_reserved_at: datetime | None = None
    protective_order: ProtectiveOrder | None = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class ResearchRunStatus(str, Enum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class ResearchRun(BaseModel):
    """One run of the multi-agent research graph for one symbol and date.

    It records what the agents said and decided. It never places an order: a
    separate deterministic step may turn ``portfolio_decision`` into a proposal.
    """

    id: str = Field(default_factory=lambda: new_id("research"))
    symbol: str
    trade_date: str
    status: ResearchRunStatus = ResearchRunStatus.RUNNING
    agent_id: str | None = None
    analysts: list[str] = Field(default_factory=list)
    provider: str = ""
    deep_model: str = ""
    quick_model: str = ""
    instrument_context: str = ""
    portfolio_context: str = ""
    past_context: str = ""
    reports: dict[str, str] = Field(default_factory=dict)
    investment_debate: str = ""
    investment_plan: str = ""
    trader_plan: str = ""
    trader_proposal: dict[str, Any] | None = None
    risk_debate: str = ""
    final_decision: str = ""
    rating: str | None = None
    portfolio_decision: dict[str, Any] | None = None
    error: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    completed_at: datetime | None = None
    selection: dict[str, Any] = Field(
        default_factory=lambda: {"reason": "direct request"}
    )
    # Set when the run continued a checkpoint left by an interrupted attempt.
    resumed_from_step: int | None = None
    # Token totals and per-call digests from research/budget.RunGuard.
    usage: dict[str, Any] = Field(default_factory=dict)
    duration_seconds: float | None = None
    proposal_id: str | None = None
    bridge_outcome: str | None = None
    # The approved research parameter snapshot the run used (None: env defaults only).
    parameter_snapshot_id: str | None = None
    # Tool results the run received, numbered E1, E2, ... (research/tools/evidence.py).
    evidence: list[dict[str, Any]] = Field(default_factory=list)
    # The evidence gate's check of the decision's claims; None for runs made before it.
    evidence_gate: dict[str, Any] | None = None
    # The dynamic analyst planner's choice (research/planner.py); None with fixed selection.
    analyst_plan: dict[str, Any] | None = None
    # Each analyst's lean (research/credit/leans.py), keyed by report: direction, confidence, rating.
    analyst_leans: dict[str, dict[str, str]] = Field(default_factory=dict)
    # The credit record block each scored role saw (research/credit/prompts.py), by role.
    credit_records: dict[str, str] = Field(default_factory=dict)
    # TRADING_PLATFORM_BROKER_GATEWAY when the run was made (paper or live credit).
    broker_mode: str | None = None


class ResearchDocument(BaseModel):
    """A stored news article or fundamentals snapshot, readable only from ``published_at`` on.

    News carries the article's publication time. A fundamentals snapshot is what the
    vendor served when it was fetched, so its ``published_at`` is the fetch time.
    """

    id: str
    availability_status: Literal["verified", "assumed", "unknown"] = "unknown"
    kind: str  # "news" or "fundamentals"
    symbol: str
    title: str = ""
    body: str = ""
    source: str = ""
    url: str = ""
    published_at: datetime
    fetched_at: datetime = Field(default_factory=utc_now)


class DecisionOutcome(BaseModel):
    """A research decision scored once its holding window has traded."""

    research_run_id: str
    symbol: str
    trade_date: str
    rating: str
    benchmark: str
    holding_days: int
    raw_return: float
    benchmark_return: float
    alpha_return: float
    resolution_date: str
    # The close the position was entered at: the trade date's own for a run that
    # finished before the close, else the next one. None for outcomes settled
    # before the entry was recorded, which all entered at the trade date's close.
    entry_date: str | None = None
    reflection: str = ""
    settled_at: datetime = Field(default_factory=utc_now)


class GoldenCaseStatus(str, Enum):
    CANDIDATE = "candidate"
    APPROVED = "approved"
    REJECTED = "rejected"


class CaseReview(BaseModel):
    """An operator's verdict on an evaluation case: approve or reject, by whom, and why."""

    approve: bool
    reviewed_by: str | None = None
    note: str = ""

    @property
    def status(self) -> GoldenCaseStatus:
        return GoldenCaseStatus.APPROVED if self.approve else GoldenCaseStatus.REJECTED

    def changes(self) -> dict[str, Any]:
        """The fields a reviewed case takes."""
        return {
            "status": self.status,
            "reviewed_by": self.reviewed_by,
            "review_note": self.note,
            "updated_at": utc_now(),
        }


class GoldenCase(BaseModel):
    """A past decision whose outcome is known, frozen as an evaluation case.

    ``inputs`` holds a copy of the stored bars, news and fundamentals the agents
    could see on ``trade_date``, so a replay reads the same data every time. A case
    joins the evaluation set only once an operator approves it.
    """

    id: str = Field(default_factory=lambda: new_id("golden"))
    research_run_id: str
    symbol: str
    trade_date: str
    # "research_decision" (settled against the benchmark) or "broker_trade" (realized).
    sources: list[str] = Field(default_factory=list)
    original_rating: str | None = None
    # "clear_win", "clear_loss" or "disagreement" (research/evals/golden.py).
    selection: str
    selection_score: float = 0.0
    # alpha_return / raw_return / benchmark_return / holding_days / benchmark /
    # resolution_date from settlement; realized_gain / realized_return from the broker.
    outcome: dict[str, Any] = Field(default_factory=dict)
    instrument_context: str = ""
    inputs: dict[str, Any] = Field(default_factory=dict)
    input_summary: dict[str, Any] = Field(default_factory=dict)
    status: GoldenCaseStatus = GoldenCaseStatus.CANDIDATE
    reviewed_by: str | None = None
    review_note: str = ""
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class EvalRunStatus(str, Enum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class EvalRun(BaseModel):
    """A replay of the approved golden cases with one set of research parameters."""

    id: str = Field(default_factory=lambda: new_id("eval"))
    # "research" (golden research cases) or "triage" (confirmed incidents).
    suite: str = "research"
    label: str = ""
    status: EvalRunStatus = EvalRunStatus.RUNNING
    # The parameters every case ran with, after validation.
    parameters: dict[str, Any] = Field(default_factory=dict)
    # Set when the parameters were the active snapshot's.
    parameter_snapshot_id: str | None = None
    # Set when the parameters were a proposed change's.
    change_id: str | None = None
    case_ids: list[str] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)
    # One row per case: rating, hit, gate result, tokens, run id or error.
    cases: list[dict[str, Any]] = Field(default_factory=list)
    error: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    completed_at: datetime | None = None


# Research runs made by an eval replay carry this agent id prefix. They are scored by
# the eval itself: decision memory doesn't settle them and the bridge won't propose them.
EVAL_AGENT_PREFIX = "eval:"


def is_eval_run(run: ResearchRun) -> bool:
    return bool(run.agent_id) and run.agent_id.startswith(EVAL_AGENT_PREFIX)


# Research runs made by a research backtest (research/evals/backtest.py) carry this prefix and
# the backtest id. Decision memory settles them for the backtest's score, but their
# lessons stay inside that backtest, and the bridge won't propose them as orders.
BACKTEST_AGENT_PREFIX = "backtest:"


def is_backtest_run(run: ResearchRun) -> bool:
    return bool(run.agent_id) and run.agent_id.startswith(BACKTEST_AGENT_PREFIX)


class IncidentStatus(str, Enum):
    OPEN = "open"
    DIAGNOSED = "diagnosed"
    RESOLVED = "resolved"


# What the triage agent may name as an incident's cause, and what an operator confirms.
CAUSE_CATEGORIES = (
    "stale_or_missing_data",
    "broker_auth",
    "broker_rejection",
    "stale_order",
    "reconciliation_drift",
    "configuration",
    "llm_budget_or_provider",
    "external_outage",
    "code_bug",
    "unknown",
)


class Incident(BaseModel):
    """Something that went wrong on the platform, and the triage agent's diagnosis of it.

    Opened by a failed task, a live-safety error, a broker rejection or on demand.
    The agent only reads and suggests; the operator acts and confirms the cause.
    """

    id: str = Field(default_factory=lambda: new_id("incident"))
    # task_failed / safety_error / reconciliation_mismatch / broker_rejection /
    # unknown_agent_order / on_demand
    kind: str
    severity: Literal["normal", "high"] = "normal"
    # Repeats of the same problem while it is open share an incident.
    fingerprint: str
    title: str
    details: dict[str, Any] = Field(default_factory=dict)
    # Records behind it, such as "task:<id>" or "broker_order:<id>".
    sources: list[str] = Field(default_factory=list)
    occurrences: int = 1
    status: IncidentStatus = IncidentStatus.OPEN
    # likely_cause, cause_category, next_step, next_step_action, confidence, claims.
    diagnosis: dict[str, Any] | None = None
    diagnosis_error: str | None = None
    evidence: list[dict[str, Any]] = Field(default_factory=list)
    evidence_gate: dict[str, Any] | None = None
    usage: dict[str, Any] = Field(default_factory=dict)
    diagnosed_at: datetime | None = None
    confirmed_cause: str | None = None
    confirmed_category: str | None = None
    resolved_by: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    last_seen_at: datetime = Field(default_factory=utc_now)


class TriageCase(BaseModel):
    """A resolved incident with a confirmed cause, frozen as a test case for the triage agent.

    ``evidence`` holds the tool results the agent saw, so a replay serves the same
    data without reading the live platform.
    """

    id: str = Field(default_factory=lambda: new_id("triage_case"))
    incident_id: str
    kind: str
    title: str
    details: dict[str, Any] = Field(default_factory=dict)
    evidence: list[dict[str, Any]] = Field(default_factory=list)
    confirmed_category: str
    confirmed_cause: str = ""
    original_category: str | None = None
    status: GoldenCaseStatus = GoldenCaseStatus.CANDIDATE
    reviewed_by: str | None = None
    review_note: str = ""
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class DeskQuestion(BaseModel):
    """A question asked of the desk and its answer, with the evidence the answer cites."""

    id: str = Field(default_factory=lambda: new_id("desk"))
    question: str
    asked_by: str | None = None
    # answer, confidence, claims (assistants/readonly_agent.py); None when it failed.
    answer: dict[str, Any] | None = None
    error: str | None = None
    evidence: list[dict[str, Any]] = Field(default_factory=list)
    evidence_gate: dict[str, Any] | None = None
    usage: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)


class CreditTierState(BaseModel):
    """The tier that sizes a Portfolio Manager key's trades (credit_mode size).

    ``tier`` is in force. A move to a tier with less risk is applied at once; a move
    to one with more risk waits in ``pending_tier`` until a person approves it
    (docs/agent-credit.md, M.4).
    """

    key: str
    tier: str = "standard"
    computed_tier: str = "standard"
    evidence: dict[str, Any] = Field(default_factory=dict)
    pending_tier: str | None = None
    requested_at: datetime | None = None
    approved_by: str | None = None
    updated_at: datetime = Field(default_factory=utc_now)


class CreditEntry(BaseModel):
    """One line of an agent's credit ledger (research/credit/ledger.py). Written once, never edited.

    ``kind`` is "direction" (the call against the settled alpha) or "money" (the
    realized result of the position the decision opened). ``s`` is the entry's share
    of the decision's score; points are ``round(100 * s)``.
    """

    id: str  # "<run id>:<role>:<kind>", so posting twice is a no-op
    kind: str
    key: str
    role: str
    agent_id: str | None = None
    model: str = ""
    prompt_version: str = ""
    research_run_id: str
    proposal_id: str | None = None
    scope: str  # "live", "paper" or "backtest"
    symbol: str
    trade_date: str
    resolution_date: str
    rating: str | None = None
    traded: bool = False
    alpha: float | None = None
    sigma: float | None = None
    z: float | None = None
    s_dir: float | None = None
    s_money: float | None = None
    r_multiple: float | None = None
    s: float
    points: int
    sector: str | None = None
    regime: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
