from __future__ import annotations

from abc import ABC, abstractmethod
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timezone
from threading import Lock, RLock
from typing import Protocol, TypeVar

from pydantic import BaseModel

from .market_data import PriceBar
from .models import (
    AccountState,
    Agent,
    AgentMessage,
    AgentTask,
    BacktestRecord,
    BrokerOrderSnapshot,
    DailyReviewReport,
    ObservationRecord,
    OrderProposal,
    PortfolioPosition,
    StrategyParameterChange,
    StrategyParameterSnapshot,
    ResearchRun,
    DecisionOutcome,
    ResearchDocument,
    GoldenCase,
    EvalRun,
    Incident,
    TriageCase,
    DeskQuestion,
    CreditEntry,
    CreditTierState,
    WorkerHeartbeat,
    AutomationState,
    PaperPermission,
    LoopReport,
    NotificationState,
)

ModelT = TypeVar("ModelT", bound=BaseModel)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


@dataclass(frozen=True)
class PublishedWindow:
    """A point-in-time read: documents published in [since, as_of], either end open."""

    since: datetime | None = None
    as_of: datetime | None = None

    def holds(self, published_at: datetime) -> bool:
        at = _aware(published_at)
        return (self.as_of is None or at <= _aware(self.as_of)) and (
            self.since is None or at >= _aware(self.since)
        )

    def select(
        self, documents, symbol: str, kind: str, limit: int
    ) -> list[ResearchDocument]:
        """Documents of the symbol and kind published in the window, newest first."""
        symbol = symbol.strip().upper()
        kept = [
            d
            for d in documents
            if d.symbol == symbol and d.kind == kind and self.holds(d.published_at)
        ]
        return sorted(kept, key=lambda d: _aware(d.published_at), reverse=True)[:limit]


ALL_TIME = PublishedWindow()


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def bars_as_of(bars: list[PriceBar], as_of: datetime | None) -> list[PriceBar]:
    """Bars sorted by time, keeping only those stamped at or before ``as_of``.

    The point-in-time rule for every stored-bar read: a run dated ``as_of``
    never sees a later bar. Naive timestamps are treated as UTC.
    """
    ordered = sorted(bars, key=lambda bar: _aware(bar.timestamp))
    if as_of is None:
        return ordered
    cutoff = _aware(as_of)
    return [bar for bar in ordered if _aware(bar.timestamp) <= cutoff]


def prepare_price_bar_batch(
    current: list[PriceBar], updates: list[PriceBar]
) -> list[PriceBar]:
    """Validate the resulting price basis and retain known splits when a source omits them."""
    merged = {(bar.symbol, bar.timestamp.isoformat()): bar for bar in current}
    prepared = []
    for bar in updates:
        key = (bar.symbol, bar.timestamp.isoformat())
        previous = merged.get(key)
        if (
            bar.price_basis == "as_traded"
            and bar.split_ratio is None
            and previous
            and previous.price_basis == bar.price_basis
            and previous.split_ratio is not None
        ):
            bar = bar.model_copy(update={"split_ratio": previous.split_ratio})
        prepared.append(bar)
        merged[key] = bar
    by_symbol: dict[str, set[str | None]] = {}
    for bar in merged.values():
        by_symbol.setdefault(bar.symbol, set()).add(bar.price_basis)
    for symbol, bases in by_symbol.items():
        if len(bases) > 1:
            raise ValueError(
                f"{symbol} bar update would mix price bases; replace the entire legacy series"
            )
    return prepared


class Repository(Protocol):
    def add_agent(self, agent: Agent) -> Agent: ...
    def add_agent_once(self, agent: Agent) -> bool: ...
    def transition_automation(
        self, state: AutomationState, event: str, actor: str
    ) -> None: ...
    def loop_reports(self, kind: str) -> list[LoopReport]: ...
    def save_loop_report(self, kind: str, report: LoopReport) -> None: ...
    def registry(self): ...
    def seed_registry(self, state): ...
    def save_registry(self, state): ...
    def sleeve_book(self): ...
    def save_sleeves(self, book): ...
    def save_fill(self, snapshot, position, ledger): ...
    def paper_permission(self) -> PaperPermission: ...
    def save_paper_permission(self, entry: PaperPermission) -> None: ...
    def automation_events(self) -> list[dict]: ...
    def automation_state(self) -> AutomationState | None: ...
    def save_automation(self, state: AutomationState) -> None: ...
    def notification_state(self, scope: str = "operator") -> NotificationState: ...
    def save_notification_state(
        self, state: NotificationState, scope: str = "operator"
    ) -> None: ...
    def audit_since(self, cursor: int, since: datetime) -> list[dict]: ...
    def get_worker_heartbeat(self) -> WorkerHeartbeat | None: ...
    def save_worker_heartbeat(self, heartbeat: WorkerHeartbeat) -> None: ...
    def get_agent(self, agent_id: str) -> Agent | None: ...
    def list_agents(self) -> list[Agent]: ...
    def add_task(self, task: AgentTask) -> AgentTask: ...
    def add_task_once(self, task: AgentTask) -> bool: ...
    def scheduled_jobs(self, agent_id: str, day: str) -> set[str]: ...
    def get_task(self, task_id: str) -> AgentTask | None: ...
    def list_tasks(
        self, status: str | None = None, limit: int = 20
    ) -> list[AgentTask]: ...
    def list_tasks_for_agent(
        self, agent_id: str, status: str | None = None, limit: int = 20
    ) -> list[AgentTask]: ...
    def save_task(self, task: AgentTask) -> AgentTask: ...
    def add_message(self, message: AgentMessage) -> AgentMessage: ...
    def get_message(self, message_id: str) -> AgentMessage | None: ...
    def list_messages(
        self, unread_only: bool = False, limit: int = 20
    ) -> list[AgentMessage]: ...
    def list_messages_for_agent(
        self, agent_id: str, unread_only: bool = False, limit: int = 20
    ) -> list[AgentMessage]: ...
    def save_message(self, message: AgentMessage) -> AgentMessage: ...
    def add_proposal(self, proposal: OrderProposal) -> OrderProposal: ...
    def get_proposal(self, proposal_id: str) -> OrderProposal | None: ...
    def list_proposals(
        self, status: str | None = None, limit: int | None = 50
    ) -> list[OrderProposal]: ...
    def save_proposal(self, proposal: OrderProposal) -> OrderProposal: ...
    def save_broker_order(
        self, snapshot: BrokerOrderSnapshot
    ) -> BrokerOrderSnapshot: ...
    def get_broker_order(self, broker_order_id: str) -> BrokerOrderSnapshot | None: ...
    def list_broker_orders(self, limit: int = 50) -> list[BrokerOrderSnapshot]: ...
    def save_position(self, position: PortfolioPosition) -> PortfolioPosition: ...
    def get_position(self, symbol: str) -> PortfolioPosition | None: ...
    def list_positions(self) -> list[PortfolioPosition]: ...
    def save_account_state(self, account: AccountState) -> AccountState: ...
    def get_account_state(self) -> AccountState | None: ...
    def market_history(self) -> list[PriceBar]: ...
    def save_price_bars(self, bars: list[PriceBar]) -> list[PriceBar]: ...
    def list_price_bars(
        self, symbol: str, limit: int | None = 200, as_of: datetime | None = None
    ) -> list[PriceBar]: ...
    def save_backtest(self, record: BacktestRecord) -> BacktestRecord: ...
    def get_backtest(self, backtest_id: str) -> BacktestRecord | None: ...
    def list_backtests(
        self, symbol: str | None = None, limit: int = 50
    ) -> list[BacktestRecord]: ...
    def save_observation(self, record: ObservationRecord) -> ObservationRecord: ...
    def get_observation(self, observation_id: str) -> ObservationRecord | None: ...
    def list_observations(
        self, status: str | None = None, symbol: str | None = None, limit: int = 50
    ) -> list[ObservationRecord]: ...
    def save_daily_report(self, report: DailyReviewReport) -> DailyReviewReport: ...
    def get_daily_report(self, report_id: str) -> DailyReviewReport | None: ...
    def list_daily_reports(self, limit: int = 50) -> list[DailyReviewReport]: ...
    def save_parameter_snapshot(
        self, snapshot: StrategyParameterSnapshot
    ) -> StrategyParameterSnapshot: ...
    def get_parameter_snapshot(
        self, snapshot_id: str
    ) -> StrategyParameterSnapshot | None: ...
    def list_parameter_snapshots(
        self, strategy_id: str | None = None, active_only: bool = False, limit: int = 50
    ) -> list[StrategyParameterSnapshot]: ...
    def save_parameter_change(
        self, change: StrategyParameterChange
    ) -> StrategyParameterChange: ...
    def get_parameter_change(
        self, change_id: str
    ) -> StrategyParameterChange | None: ...
    def list_parameter_changes(
        self, strategy_id: str | None = None, status: str | None = None, limit: int = 50
    ) -> list[StrategyParameterChange]: ...
    def save_research_run(self, run: ResearchRun) -> ResearchRun: ...
    def get_research_run(self, run_id: str) -> ResearchRun | None: ...
    def record_research_plan(
        self, run_id: str, proposal: OrderProposal | None, outcome: str
    ) -> tuple[str | None, bool]: ...
    def list_research_runs(
        self, symbol: str | None = None, limit: int = 50
    ) -> list[ResearchRun]: ...
    def save_decision_outcome(self, outcome: DecisionOutcome) -> DecisionOutcome: ...
    def get_decision_outcome(self, research_run_id: str) -> DecisionOutcome | None: ...
    def list_decision_outcomes(
        self, symbol: str | None = None, limit: int = 500
    ) -> list[DecisionOutcome]: ...
    def save_research_documents(self, documents: list[ResearchDocument]) -> int: ...
    def list_research_documents(
        self,
        symbol: str,
        kind: str,
        published: PublishedWindow = ALL_TIME,
        limit: int = 50,
    ) -> list[ResearchDocument]: ...
    def list_research_document_symbols(self, kind: str) -> list[str]: ...
    def save_golden_case(self, case: GoldenCase) -> GoldenCase: ...
    def get_golden_case(self, case_id: str) -> GoldenCase | None: ...
    def list_golden_cases(
        self, status: str | None = None, limit: int = 500
    ) -> list[GoldenCase]: ...
    def save_eval_run(self, run: EvalRun) -> EvalRun: ...
    def get_eval_run(self, eval_id: str) -> EvalRun | None: ...
    def list_eval_runs(self, limit: int = 50) -> list[EvalRun]: ...
    def save_incident(self, incident: Incident) -> Incident: ...
    def get_incident(self, incident_id: str) -> Incident | None: ...
    def list_incidents(
        self, status: str | None = None, limit: int = 100
    ) -> list[Incident]: ...
    def save_triage_case(self, case: TriageCase) -> TriageCase: ...
    def get_triage_case(self, case_id: str) -> TriageCase | None: ...
    def list_triage_cases(
        self, status: str | None = None, limit: int = 500
    ) -> list[TriageCase]: ...
    def save_desk_question(self, question: DeskQuestion) -> DeskQuestion: ...
    def add_credit_entry(self, entry: CreditEntry) -> bool: ...
    def list_credit_entries(self) -> list[CreditEntry]: ...
    def save_credit_tier(self, state: CreditTierState) -> CreditTierState: ...
    def get_credit_tier(self, key: str) -> CreditTierState | None: ...
    def list_credit_tiers(self) -> list[CreditTierState]: ...
    def get_desk_question(self, question_id: str) -> DeskQuestion | None: ...
    def list_desk_questions(self, limit: int = 50) -> list[DeskQuestion]: ...
    def audit(self, event_type: str, **payload) -> None: ...
    def list_audit_events(self) -> list[dict]: ...


AUTOMATION_EVENTS = (
    "pipeline_cycle_completed",
    "pipeline_cycle_aborted",
    "live_safety_checked",
    "automation_equity",
    "portfolio_synced",
)


def select_incidents(
    incidents, status: str | None = None, limit: int = 100
) -> list[Incident]:
    """Incidents with ``status`` (any when None), most recently seen first."""
    wanted = None if status is None else str(getattr(status, "value", status))
    chosen = [i for i in incidents if wanted is None or i.status.value == wanted]
    return sorted(chosen, key=lambda i: (i.last_seen_at, i.id), reverse=True)[:limit]


def select_golden_cases(
    cases, status: str | None = None, limit: int = 500
) -> list[GoldenCase]:
    """Cases with ``status`` (any when None), oldest first so a set keeps its order."""
    wanted = None if status is None else str(getattr(status, "value", status))
    chosen = [c for c in cases if wanted is None or c.status.value == wanted]
    return sorted(chosen, key=lambda c: (c.created_at, c.id))[:limit]


def document_id(kind: str, symbol: str, key: str) -> str:
    """Stable id: the same article or snapshot fetched twice is stored once."""
    import hashlib

    return f"{kind}:{symbol.strip().upper()}:{hashlib.sha256(key.encode('utf-8')).hexdigest()[:20]}"


class RecordStore(ABC):
    """Every ``Repository`` method, written once over a few storage primitives.

    A backend stores each record as (kind, id) -> model and supplies the
    primitives: ``_put``, ``_get``, ``_list`` and ``_add_new``. It also supplies the
    operations that need its own locking or transactions: price bars, the
    research plan, and the audit log. Everything else, every filter, key and
    sort order, lives here, so the in-memory and SQLite stores can't drift.
    """

    # -- storage primitives -------------------------------------------------------

    @abstractmethod
    def _put(self, kind: str, object_id: str, model: BaseModel) -> None: ...

    @abstractmethod
    def _get(
        self, kind: str, object_id: str, model_type: type[ModelT]
    ) -> ModelT | None: ...

    @abstractmethod
    def _list(self, kind: str, model_type: type[ModelT]) -> list[ModelT]: ...

    @abstractmethod
    def _add_new(self, kind: str, items: list[tuple[str, BaseModel]]) -> int:
        """Store the items whose id is not taken yet; returns how many were added."""

    def market_history(self):
        return self._list("price_bar", PriceBar)

    # -- operations each backend implements ---------------------------------------

    @abstractmethod
    def save_price_bars(self, bars: list[PriceBar]) -> list[PriceBar]: ...

    @abstractmethod
    def list_price_bars(
        self, symbol: str, limit: int | None = 200, as_of: datetime | None = None
    ) -> list[PriceBar]: ...

    @abstractmethod
    def record_research_plan(
        self, run_id: str, proposal: OrderProposal | None, outcome: str
    ) -> tuple[str | None, bool]:
        """Store a plan and its optional proposal together, preserving any existing proposal."""

    @abstractmethod
    def audit(self, event_type: str, **payload) -> None: ...

    @abstractmethod
    def list_audit_events(self) -> list[dict]: ...

    # -- agents, tasks and messages -----------------------------------------------

    def add_agent_once(self, agent: Agent) -> bool:
        return bool(self._add_new("agent", [(agent.id, agent)]))

    def add_agent(self, agent: Agent) -> Agent:
        self._put("agent", agent.id, agent)
        return agent

    @abstractmethod
    def transition_automation(
        self, state: AutomationState, event: str, actor: str
    ) -> None:
        """Commit the state and its notification event together."""

    def loop_reports(self, kind: str) -> list[LoopReport]:
        return sorted(
            self._list("loop_" + kind, LoopReport), key=lambda r: r.day, reverse=True
        )

    def save_loop_report(self, kind: str, report: LoopReport) -> None:
        self._put("loop_" + kind, report.day.isoformat(), report)

    def registry(self):
        from ..strategies.registry import Registry

        return self._get("registry", "us_equity", Registry)

    def seed_registry(self, state):
        return self._add_new("registry", [("us_equity", state)])

    def save_registry(self, state):
        self._put("registry", "us_equity", state)

    def sleeve_book(self):
        from ..strategies.sleeves import SleeveBook

        return self._get("portfolio", "sleeves", SleeveBook)

    def save_fill(self, snapshot, position, ledger):
        # In-memory reconciliation holds the sleeve lock. SQLite overrides this
        # with one transaction so retries always see the matching watermark.
        self.save_broker_order(snapshot)
        self.save_position(position)
        self.save_sleeves(ledger)

    def save_sleeves(self, book):
        self._put("portfolio", "sleeves", book)

    def paper_permission(self) -> PaperPermission:
        return (
            self._get("strategy_registry", "llm_multi_agent_v1", PaperPermission)
            or PaperPermission()
        )

    def save_paper_permission(self, entry: PaperPermission) -> None:
        self._put("strategy_registry", entry.strategy_id, entry)

    def automation_events(self) -> list[dict]:
        return [
            e for e in self.list_audit_events() if e["event_type"] in AUTOMATION_EVENTS
        ]

    def automation_state(self) -> AutomationState | None:
        return self._get("automation", "platform", AutomationState)

    def save_automation(self, state: AutomationState) -> None:
        self._put("automation", "platform", state)

    def notification_state(self, scope: str = "operator") -> NotificationState:
        state = self._get("notifications", scope, NotificationState)
        return state or NotificationState()

    def save_notification_state(
        self, state: NotificationState, scope: str = "operator"
    ) -> None:
        self._put("notifications", scope, state)

    def audit_since(self, cursor: int, since: datetime) -> list[dict]:
        return [
            {**event, "id": i}
            for i, event in enumerate(self.list_audit_events(), 1)
            if i > cursor and datetime.fromisoformat(event["created_at"]) >= since
        ]

    def get_worker_heartbeat(self) -> WorkerHeartbeat | None:
        return self._get("worker_heartbeat", "worker", WorkerHeartbeat)

    def save_worker_heartbeat(self, heartbeat: WorkerHeartbeat) -> None:
        self._put("worker_heartbeat", "worker", heartbeat)

    def get_agent(self, agent_id: str) -> Agent | None:
        return self._get("agent", agent_id, Agent)

    def list_agents(self) -> list[Agent]:
        return self._list("agent", Agent)

    def add_task(self, task: AgentTask) -> AgentTask:
        return self.save_task(task)

    def scheduled_jobs(self, agent_id: str, day: str) -> set[str]:
        return {
            task.payload["schedule_job"]
            for task in self._list("task", AgentTask)
            if task.agent_id == agent_id
            and task.payload.get("schedule_date") == day
            and isinstance(task.payload.get("schedule_job"), str)
        }

    def add_task_once(self, task: AgentTask) -> bool:
        """Claim a deterministic schedule slot without resetting existing work."""
        return bool(self._add_new("task", [(task.id, task)]))

    def save_task(self, task: AgentTask) -> AgentTask:
        self._put("task", task.id, task)
        return task

    def get_task(self, task_id: str) -> AgentTask | None:
        return self._get("task", task_id, AgentTask)

    def list_tasks(self, status: str | None = None, limit: int = 20) -> list[AgentTask]:
        return _oldest_first(_with_status(self._list("task", AgentTask), status), limit)

    def list_tasks_for_agent(
        self, agent_id: str, status: str | None = None, limit: int = 20
    ) -> list[AgentTask]:
        tasks = [t for t in self._list("task", AgentTask) if t.agent_id == agent_id]
        return _oldest_first(_with_status(tasks, status), limit)

    def add_message(self, message: AgentMessage) -> AgentMessage:
        return self.save_message(message)

    def save_message(self, message: AgentMessage) -> AgentMessage:
        self._put("message", message.id, message)
        return message

    def get_message(self, message_id: str) -> AgentMessage | None:
        return self._get("message", message_id, AgentMessage)

    def list_messages(
        self, unread_only: bool = False, limit: int = 20
    ) -> list[AgentMessage]:
        return _oldest_first(
            _unread(self._list("message", AgentMessage), unread_only), limit
        )

    def list_messages_for_agent(
        self, agent_id: str, unread_only: bool = False, limit: int = 20
    ) -> list[AgentMessage]:
        messages = [
            m for m in self._list("message", AgentMessage) if m.agent_id == agent_id
        ]
        return _oldest_first(_unread(messages, unread_only), limit)

    # -- proposals, broker orders, positions and the account ----------------------

    def add_proposal(self, proposal: OrderProposal) -> OrderProposal:
        return self.save_proposal(proposal)

    def save_proposal(self, proposal: OrderProposal) -> OrderProposal:
        self._put("proposal", proposal.id, proposal)
        return proposal

    def get_proposal(self, proposal_id: str) -> OrderProposal | None:
        return self._get("proposal", proposal_id, OrderProposal)

    def list_proposals(
        self, status: str | None = None, limit: int | None = 50
    ) -> list[OrderProposal]:
        return _newest_first(
            _with_status(self._list("proposal", OrderProposal), status), limit
        )

    def save_broker_order(self, snapshot: BrokerOrderSnapshot) -> BrokerOrderSnapshot:
        self._put("broker_order", snapshot.broker_order_id, snapshot)
        return snapshot

    def get_broker_order(self, broker_order_id: str) -> BrokerOrderSnapshot | None:
        return self._get("broker_order", broker_order_id, BrokerOrderSnapshot)

    def list_broker_orders(self, limit: int = 50) -> list[BrokerOrderSnapshot]:
        return _newest_first(
            self._list("broker_order", BrokerOrderSnapshot), limit, "observed_at"
        )

    def save_position(self, position: PortfolioPosition) -> PortfolioPosition:
        self._put("position", position.symbol.upper(), position)
        return position

    def get_position(self, symbol: str) -> PortfolioPosition | None:
        return self._get("position", symbol.upper(), PortfolioPosition)

    def list_positions(self) -> list[PortfolioPosition]:
        return self._list("position", PortfolioPosition)

    def save_account_state(self, account: AccountState) -> AccountState:
        self._put("account_state", "default", account)
        return account

    def get_account_state(self) -> AccountState | None:
        return self._get("account_state", "default", AccountState)

    # -- backtests, observations, reports and parameters --------------------------

    def save_backtest(self, record: BacktestRecord) -> BacktestRecord:
        self._put("backtest", record.id, record)
        return record

    def get_backtest(self, backtest_id: str) -> BacktestRecord | None:
        return self._get("backtest", backtest_id, BacktestRecord)

    def list_backtests(
        self, symbol: str | None = None, limit: int = 50
    ) -> list[BacktestRecord]:
        return _newest_first(
            _for_symbol(self._list("backtest", BacktestRecord), symbol), limit
        )

    def save_observation(self, record: ObservationRecord) -> ObservationRecord:
        saved = record.model_copy(update={"symbol": record.symbol.strip().upper()})
        self._put("observation", saved.id, saved)
        return saved

    def get_observation(self, observation_id: str) -> ObservationRecord | None:
        return self._get("observation", observation_id, ObservationRecord)

    def list_observations(
        self, status: str | None = None, symbol: str | None = None, limit: int = 50
    ) -> list[ObservationRecord]:
        records = _with_status(self._list("observation", ObservationRecord), status)
        return _newest_first(_for_symbol(records, symbol), limit)

    def save_daily_report(self, report: DailyReviewReport) -> DailyReviewReport:
        self._put("daily_report", report.id, report)
        return report

    def get_daily_report(self, report_id: str) -> DailyReviewReport | None:
        return self._get("daily_report", report_id, DailyReviewReport)

    def list_daily_reports(self, limit: int = 50) -> list[DailyReviewReport]:
        return _newest_first(
            self._list("daily_report", DailyReviewReport), limit, "generated_at"
        )

    def save_parameter_snapshot(
        self, snapshot: StrategyParameterSnapshot
    ) -> StrategyParameterSnapshot:
        self._put("parameter_snapshot", snapshot.id, snapshot)
        return snapshot

    def get_parameter_snapshot(
        self, snapshot_id: str
    ) -> StrategyParameterSnapshot | None:
        return self._get("parameter_snapshot", snapshot_id, StrategyParameterSnapshot)

    def list_parameter_snapshots(
        self, strategy_id: str | None = None, active_only: bool = False, limit: int = 50
    ) -> list[StrategyParameterSnapshot]:
        snapshots = _for_strategy(
            self._list("parameter_snapshot", StrategyParameterSnapshot), strategy_id
        )
        if active_only:
            snapshots = [snapshot for snapshot in snapshots if snapshot.active]
        return _newest_first(snapshots, limit)

    def save_parameter_change(
        self, change: StrategyParameterChange
    ) -> StrategyParameterChange:
        self._put("parameter_change", change.id, change)
        return change

    def get_parameter_change(self, change_id: str) -> StrategyParameterChange | None:
        return self._get("parameter_change", change_id, StrategyParameterChange)

    def list_parameter_changes(
        self, strategy_id: str | None = None, status: str | None = None, limit: int = 50
    ) -> list[StrategyParameterChange]:
        changes = _for_strategy(
            self._list("parameter_change", StrategyParameterChange), strategy_id
        )
        return _newest_first(_with_status(changes, status), limit)

    # -- research -----------------------------------------------------------------

    def save_research_run(self, run: ResearchRun) -> ResearchRun:
        self._put("research_run", run.id, run)
        return run

    def get_research_run(self, run_id: str) -> ResearchRun | None:
        return self._get("research_run", run_id, ResearchRun)

    def list_research_runs(
        self, symbol: str | None = None, limit: int = 50
    ) -> list[ResearchRun]:
        return _newest_first(
            _for_symbol(self._list("research_run", ResearchRun), symbol), limit
        )

    def save_decision_outcome(self, outcome: DecisionOutcome) -> DecisionOutcome:
        self._put("decision_outcome", outcome.research_run_id, outcome)
        return outcome

    def get_decision_outcome(self, research_run_id: str) -> DecisionOutcome | None:
        return self._get("decision_outcome", research_run_id, DecisionOutcome)

    def list_decision_outcomes(
        self, symbol: str | None = None, limit: int = 500
    ) -> list[DecisionOutcome]:
        outcomes = _for_symbol(self._list("decision_outcome", DecisionOutcome), symbol)
        return sorted(
            outcomes, key=lambda o: (o.resolution_date, o.trade_date), reverse=True
        )[:limit]

    def save_research_documents(self, documents: list[ResearchDocument]) -> int:
        return self._add_new("research_document", [(d.id, d) for d in documents])

    def list_research_documents(
        self,
        symbol: str,
        kind: str,
        published: PublishedWindow = ALL_TIME,
        limit: int = 50,
    ) -> list[ResearchDocument]:
        documents = self._list("research_document", ResearchDocument)
        return published.select(documents, symbol, kind, limit)

    def list_research_document_symbols(self, kind: str) -> list[str]:
        documents = self._list("research_document", ResearchDocument)
        return sorted({d.symbol for d in documents if d.kind == kind})

    # -- evals, incidents and the desk --------------------------------------------

    def save_golden_case(self, case: GoldenCase) -> GoldenCase:
        self._put("golden_case", case.id, case)
        return case

    def get_golden_case(self, case_id: str) -> GoldenCase | None:
        return self._get("golden_case", case_id, GoldenCase)

    def list_golden_cases(
        self, status: str | None = None, limit: int = 500
    ) -> list[GoldenCase]:
        return select_golden_cases(self._list("golden_case", GoldenCase), status, limit)

    def save_eval_run(self, run: EvalRun) -> EvalRun:
        self._put("eval_run", run.id, run)
        return run

    def get_eval_run(self, eval_id: str) -> EvalRun | None:
        return self._get("eval_run", eval_id, EvalRun)

    def list_eval_runs(self, limit: int = 50) -> list[EvalRun]:
        return _newest_first(self._list("eval_run", EvalRun), limit)

    def save_incident(self, incident: Incident) -> Incident:
        self._put("incident", incident.id, incident)
        return incident

    def get_incident(self, incident_id: str) -> Incident | None:
        return self._get("incident", incident_id, Incident)

    def list_incidents(
        self, status: str | None = None, limit: int = 100
    ) -> list[Incident]:
        return select_incidents(self._list("incident", Incident), status, limit)

    def save_triage_case(self, case: TriageCase) -> TriageCase:
        self._put("triage_case", case.id, case)
        return case

    def get_triage_case(self, case_id: str) -> TriageCase | None:
        return self._get("triage_case", case_id, TriageCase)

    def list_triage_cases(
        self, status: str | None = None, limit: int = 500
    ) -> list[TriageCase]:
        return select_golden_cases(self._list("triage_case", TriageCase), status, limit)

    def save_desk_question(self, question: DeskQuestion) -> DeskQuestion:
        self._put("desk_question", question.id, question)
        return question

    def get_desk_question(self, question_id: str) -> DeskQuestion | None:
        return self._get("desk_question", question_id, DeskQuestion)

    def list_desk_questions(self, limit: int = 50) -> list[DeskQuestion]:
        return _newest_first(self._list("desk_question", DeskQuestion), limit)

    # -- agent credit -------------------------------------------------------------

    def add_credit_entry(self, entry: CreditEntry) -> bool:
        """Add an entry unless one with its id exists; True when it was added."""
        return self._add_new("credit_entry", [(entry.id, entry)]) == 1

    def list_credit_entries(self) -> list[CreditEntry]:
        return sorted(
            self._list("credit_entry", CreditEntry),
            key=lambda e: (e.resolution_date, e.id),
        )

    def save_credit_tier(self, state: CreditTierState) -> CreditTierState:
        self._put("credit_tier", state.key, state)
        return state

    def get_credit_tier(self, key: str) -> CreditTierState | None:
        return self._get("credit_tier", key, CreditTierState)

    def list_credit_tiers(self) -> list[CreditTierState]:
        return sorted(self._list("credit_tier", CreditTierState), key=lambda s: s.key)


def _with_status(records: list[ModelT], status: str | None) -> list[ModelT]:
    if status is None:
        return records
    return [record for record in records if record.status == status]


def _unread(messages: list[AgentMessage], unread_only: bool) -> list[AgentMessage]:
    return [m for m in messages if not m.read] if unread_only else messages


def _for_symbol(records: list[ModelT], symbol: str | None) -> list[ModelT]:
    if symbol is None:
        return records
    wanted = symbol.strip().upper()
    return [record for record in records if record.symbol.upper() == wanted]


def _for_strategy(records: list[ModelT], strategy_id: str | None) -> list[ModelT]:
    if strategy_id is None:
        return records
    return [record for record in records if record.strategy_id == strategy_id]


def _oldest_first(records: list[ModelT], limit: int | None) -> list[ModelT]:
    return sorted(records, key=lambda record: record.created_at)[:limit]


def _newest_first(
    records: list[ModelT], limit: int | None, field_name: str = "created_at"
) -> list[ModelT]:
    return sorted(
        records, key=lambda record: getattr(record, field_name), reverse=True
    )[:limit]


class InMemoryStore(RecordStore):
    """The repository in process memory, for tests and the API's default store."""

    def __init__(self) -> None:
        self._records: dict[str, dict[str, BaseModel]] = defaultdict(dict)
        self.price_bars: dict[tuple[str, str], PriceBar] = {}
        self.audit_events: list[dict] = []
        self._audit_lock = RLock()
        self._research_plan_lock = Lock()
        self._price_bar_lock = Lock()

    def _put(self, kind: str, object_id: str, model: BaseModel) -> None:
        self._records[kind][object_id] = model

    def _get(
        self, kind: str, object_id: str, model_type: type[ModelT]
    ) -> ModelT | None:
        return self._records[kind].get(object_id)  # type: ignore[return-value]

    def _list(self, kind: str, model_type: type[ModelT]) -> list[ModelT]:
        return list(self._records[kind].values())  # type: ignore[arg-type]

    def _add_new(self, kind: str, items: list[tuple[str, BaseModel]]) -> int:
        table = self._records[kind]
        added = 0
        for object_id, model in items:
            if object_id not in table:
                table[object_id] = model
                added += 1
        return added

    def market_history(self):
        with self._price_bar_lock:
            return list(self.price_bars.values())

    def save_price_bars(self, bars: list[PriceBar]) -> list[PriceBar]:
        normalized = [
            bar.model_copy(update={"symbol": bar.symbol.strip().upper()})
            for bar in bars
        ]
        symbols = {bar.symbol for bar in normalized}
        with self._price_bar_lock:
            current = [
                bar for (symbol, _), bar in self.price_bars.items() if symbol in symbols
            ]
            prepared = prepare_price_bar_batch(current, normalized)
            self.price_bars.update(
                {(bar.symbol, bar.timestamp.isoformat()): bar for bar in prepared}
            )
        return prepared

    def list_price_bars(
        self, symbol: str, limit: int | None = 200, as_of: datetime | None = None
    ) -> list[PriceBar]:
        normalized_symbol = symbol.strip().upper()
        with self._price_bar_lock:
            bars = [
                bar
                for (bar_symbol, _), bar in self.price_bars.items()
                if bar_symbol == normalized_symbol
            ]
        return bars_as_of(bars, as_of)[-limit if limit is not None else None :]

    def record_research_plan(
        self, run_id: str, proposal: OrderProposal | None, outcome: str
    ) -> tuple[str | None, bool]:
        with self._research_plan_lock:
            run = self.get_research_run(run_id)
            if run is None:
                raise ValueError("research run not found")
            if run.proposal_id:
                return run.proposal_id, False
            proposal_id = proposal.id if proposal else None
            if proposal:
                self.save_proposal(proposal)
            self.save_research_run(
                run.model_copy(
                    update={"proposal_id": proposal_id, "bridge_outcome": outcome}
                )
            )
            return proposal_id, True

    def transition_automation(
        self, state: AutomationState, event: str, actor: str
    ) -> None:
        with self._audit_lock:
            index = len(self.audit_events)
            try:
                self.audit(event, actor=actor, **state.model_dump(mode="json"))
                self.save_automation(state)
            except BaseException:
                del self.audit_events[index:]
                raise

    def audit(self, event_type: str, **payload) -> None:
        with self._audit_lock:
            self.audit_events.append(
                {
                    "event_type": event_type,
                    "payload": payload,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }
            )

    def list_audit_events(self) -> list[dict]:
        with self._audit_lock:
            return list(self.audit_events)


store = InMemoryStore()
