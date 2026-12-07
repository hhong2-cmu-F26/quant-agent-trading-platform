from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timezone
from threading import Lock
from typing import Protocol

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
)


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
    def get_agent(self, agent_id: str) -> Agent | None: ...
    def list_agents(self) -> list[Agent]: ...
    def add_task(self, task: AgentTask) -> AgentTask: ...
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
        as_of: datetime | None = None,
        since: datetime | None = None,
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


def filter_documents(
    documents,
    symbol: str,
    kind: str,
    as_of: datetime | None,
    since: datetime | None,
    limit: int,
) -> list[ResearchDocument]:
    """Point-in-time read: documents of the symbol and kind published in [since, as_of], newest first."""
    symbol = symbol.strip().upper()

    def aware(value: datetime) -> datetime:
        return value if value.tzinfo else value.replace(tzinfo=UTC)

    kept = [
        d
        for d in documents
        if d.symbol == symbol
        and d.kind == kind
        and (as_of is None or aware(d.published_at) <= aware(as_of))
        and (since is None or aware(d.published_at) >= aware(since))
    ]
    return sorted(kept, key=lambda d: aware(d.published_at), reverse=True)[:limit]


@dataclass
class InMemoryStore:
    agents: dict[str, Agent] = field(default_factory=dict)
    tasks: dict[str, AgentTask] = field(default_factory=dict)
    messages: dict[str, AgentMessage] = field(default_factory=dict)
    proposals: dict[str, OrderProposal] = field(default_factory=dict)
    broker_orders: dict[str, BrokerOrderSnapshot] = field(default_factory=dict)
    positions: dict[str, PortfolioPosition] = field(default_factory=dict)
    account_state: AccountState | None = None
    price_bars: dict[tuple[str, str], PriceBar] = field(default_factory=dict)
    backtests: dict[str, BacktestRecord] = field(default_factory=dict)
    observations: dict[str, ObservationRecord] = field(default_factory=dict)
    daily_reports: dict[str, DailyReviewReport] = field(default_factory=dict)
    parameter_snapshots: dict[str, StrategyParameterSnapshot] = field(
        default_factory=dict
    )
    parameter_changes: dict[str, StrategyParameterChange] = field(default_factory=dict)
    research_runs: dict[str, ResearchRun] = field(default_factory=dict)
    decision_outcomes: dict[str, DecisionOutcome] = field(default_factory=dict)
    research_documents: dict[str, ResearchDocument] = field(default_factory=dict)
    golden_cases: dict[str, GoldenCase] = field(default_factory=dict)
    eval_runs: dict[str, EvalRun] = field(default_factory=dict)
    incidents: dict[str, Incident] = field(default_factory=dict)
    triage_cases: dict[str, TriageCase] = field(default_factory=dict)
    desk_questions: dict[str, DeskQuestion] = field(default_factory=dict)
    credit_entries: dict[str, CreditEntry] = field(default_factory=dict)
    credit_tiers: dict[str, CreditTierState] = field(default_factory=dict)
    audit_events: list[dict] = field(default_factory=list)
    _research_plan_lock: Lock = field(
        default_factory=Lock, init=False, repr=False, compare=False
    )
    _price_bar_lock: Lock = field(
        default_factory=Lock, init=False, repr=False, compare=False
    )

    def add_agent(self, agent: Agent) -> Agent:
        self.agents[agent.id] = agent
        return agent

    def get_agent(self, agent_id: str) -> Agent | None:
        return self.agents.get(agent_id)

    def list_agents(self) -> list[Agent]:
        return list(self.agents.values())

    def add_task(self, task: AgentTask) -> AgentTask:
        self.tasks[task.id] = task
        return task

    def get_task(self, task_id: str) -> AgentTask | None:
        return self.tasks.get(task_id)

    def list_tasks(self, status: str | None = None, limit: int = 20) -> list[AgentTask]:
        tasks = list(self.tasks.values())
        if status is not None:
            tasks = [task for task in tasks if task.status == status]
        return sorted(tasks, key=lambda task: task.created_at)[:limit]

    def list_tasks_for_agent(
        self, agent_id: str, status: str | None = None, limit: int = 20
    ) -> list[AgentTask]:
        tasks = [task for task in self.tasks.values() if task.agent_id == agent_id]
        if status is not None:
            tasks = [task for task in tasks if task.status == status]
        return sorted(tasks, key=lambda task: task.created_at)[:limit]

    def save_task(self, task: AgentTask) -> AgentTask:
        self.tasks[task.id] = task
        return task

    def add_message(self, message: AgentMessage) -> AgentMessage:
        self.messages[message.id] = message
        return message

    def get_message(self, message_id: str) -> AgentMessage | None:
        return self.messages.get(message_id)

    def list_messages(
        self, unread_only: bool = False, limit: int = 20
    ) -> list[AgentMessage]:
        messages = list(self.messages.values())
        if unread_only:
            messages = [message for message in messages if not message.read]
        return sorted(messages, key=lambda message: message.created_at)[:limit]

    def list_messages_for_agent(
        self, agent_id: str, unread_only: bool = False, limit: int = 20
    ) -> list[AgentMessage]:
        messages = [
            message
            for message in self.messages.values()
            if message.agent_id == agent_id
        ]
        if unread_only:
            messages = [message for message in messages if not message.read]
        return sorted(messages, key=lambda message: message.created_at)[:limit]

    def save_message(self, message: AgentMessage) -> AgentMessage:
        self.messages[message.id] = message
        return message

    def add_proposal(self, proposal: OrderProposal) -> OrderProposal:
        self.proposals[proposal.id] = proposal
        return proposal

    def get_proposal(self, proposal_id: str) -> OrderProposal | None:
        return self.proposals.get(proposal_id)

    def list_proposals(
        self, status: str | None = None, limit: int | None = 50
    ) -> list[OrderProposal]:
        proposals = list(self.proposals.values())
        if status is not None:
            proposals = [
                proposal for proposal in proposals if proposal.status == status
            ]
        return sorted(
            proposals, key=lambda proposal: proposal.created_at, reverse=True
        )[:limit]

    def save_proposal(self, proposal: OrderProposal) -> OrderProposal:
        self.proposals[proposal.id] = proposal
        return proposal

    def save_broker_order(self, snapshot: BrokerOrderSnapshot) -> BrokerOrderSnapshot:
        self.broker_orders[snapshot.broker_order_id] = snapshot
        return snapshot

    def get_broker_order(self, broker_order_id: str) -> BrokerOrderSnapshot | None:
        return self.broker_orders.get(broker_order_id)

    def list_broker_orders(self, limit: int = 50) -> list[BrokerOrderSnapshot]:
        return sorted(
            self.broker_orders.values(),
            key=lambda snapshot: snapshot.observed_at,
            reverse=True,
        )[:limit]

    def save_position(self, position: PortfolioPosition) -> PortfolioPosition:
        self.positions[position.symbol.upper()] = position
        return position

    def get_position(self, symbol: str) -> PortfolioPosition | None:
        return self.positions.get(symbol.upper())

    def list_positions(self) -> list[PortfolioPosition]:
        return list(self.positions.values())

    def save_account_state(self, account: AccountState) -> AccountState:
        self.account_state = account
        return account

    def get_account_state(self) -> AccountState | None:
        return self.account_state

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

    def save_backtest(self, record: BacktestRecord) -> BacktestRecord:
        self.backtests[record.id] = record
        return record

    def get_backtest(self, backtest_id: str) -> BacktestRecord | None:
        return self.backtests.get(backtest_id)

    def list_backtests(
        self, symbol: str | None = None, limit: int = 50
    ) -> list[BacktestRecord]:
        records = list(self.backtests.values())
        if symbol is not None:
            normalized_symbol = symbol.strip().upper()
            records = [
                record
                for record in records
                if record.symbol.upper() == normalized_symbol
            ]
        return sorted(records, key=lambda record: record.created_at, reverse=True)[
            :limit
        ]

    def save_observation(self, record: ObservationRecord) -> ObservationRecord:
        saved = record.model_copy(update={"symbol": record.symbol.strip().upper()})
        self.observations[saved.id] = saved
        return saved

    def get_observation(self, observation_id: str) -> ObservationRecord | None:
        return self.observations.get(observation_id)

    def list_observations(
        self, status: str | None = None, symbol: str | None = None, limit: int = 50
    ) -> list[ObservationRecord]:
        records = list(self.observations.values())
        if status is not None:
            records = [record for record in records if record.status == status]
        if symbol is not None:
            normalized_symbol = symbol.strip().upper()
            records = [
                record
                for record in records
                if record.symbol.upper() == normalized_symbol
            ]
        return sorted(records, key=lambda record: record.created_at, reverse=True)[
            :limit
        ]

    def save_daily_report(self, report: DailyReviewReport) -> DailyReviewReport:
        self.daily_reports[report.id] = report
        return report

    def get_daily_report(self, report_id: str) -> DailyReviewReport | None:
        return self.daily_reports.get(report_id)

    def list_daily_reports(self, limit: int = 50) -> list[DailyReviewReport]:
        return sorted(
            self.daily_reports.values(),
            key=lambda report: report.generated_at,
            reverse=True,
        )[:limit]

    def save_parameter_snapshot(
        self, snapshot: StrategyParameterSnapshot
    ) -> StrategyParameterSnapshot:
        self.parameter_snapshots[snapshot.id] = snapshot
        return snapshot

    def get_parameter_snapshot(
        self, snapshot_id: str
    ) -> StrategyParameterSnapshot | None:
        return self.parameter_snapshots.get(snapshot_id)

    def list_parameter_snapshots(
        self, strategy_id: str | None = None, active_only: bool = False, limit: int = 50
    ) -> list[StrategyParameterSnapshot]:
        snapshots = list(self.parameter_snapshots.values())
        if strategy_id is not None:
            snapshots = [
                snapshot
                for snapshot in snapshots
                if snapshot.strategy_id == strategy_id
            ]
        if active_only:
            snapshots = [snapshot for snapshot in snapshots if snapshot.active]
        return sorted(
            snapshots, key=lambda snapshot: snapshot.created_at, reverse=True
        )[:limit]

    def save_parameter_change(
        self, change: StrategyParameterChange
    ) -> StrategyParameterChange:
        self.parameter_changes[change.id] = change
        return change

    def get_parameter_change(self, change_id: str) -> StrategyParameterChange | None:
        return self.parameter_changes.get(change_id)

    def list_parameter_changes(
        self, strategy_id: str | None = None, status: str | None = None, limit: int = 50
    ) -> list[StrategyParameterChange]:
        changes = list(self.parameter_changes.values())
        if strategy_id is not None:
            changes = [
                change for change in changes if change.strategy_id == strategy_id
            ]
        if status is not None:
            changes = [change for change in changes if change.status == status]
        return sorted(changes, key=lambda change: change.created_at, reverse=True)[
            :limit
        ]

    def save_research_run(self, run: ResearchRun) -> ResearchRun:
        self.research_runs[run.id] = run
        return run

    def get_research_run(self, run_id: str) -> ResearchRun | None:
        return self.research_runs.get(run_id)

    def record_research_plan(
        self, run_id: str, proposal: OrderProposal | None, outcome: str
    ) -> tuple[str | None, bool]:
        """Store a plan and its optional proposal together, preserving any existing proposal."""
        with self._research_plan_lock:
            run = self.research_runs.get(run_id)
            if run is None:
                raise ValueError("research run not found")
            if run.proposal_id:
                return run.proposal_id, False
            proposal_id = proposal.id if proposal else None
            if proposal:
                self.proposals[proposal.id] = proposal
            self.research_runs[run_id] = run.model_copy(
                update={"proposal_id": proposal_id, "bridge_outcome": outcome}
            )
            return proposal_id, True

    def list_research_runs(
        self, symbol: str | None = None, limit: int = 50
    ) -> list[ResearchRun]:
        runs = list(self.research_runs.values())
        if symbol is not None:
            runs = [run for run in runs if run.symbol == symbol.strip().upper()]
        return sorted(runs, key=lambda run: run.created_at, reverse=True)[:limit]

    def save_decision_outcome(self, outcome: DecisionOutcome) -> DecisionOutcome:
        self.decision_outcomes[outcome.research_run_id] = outcome
        return outcome

    def get_decision_outcome(self, research_run_id: str) -> DecisionOutcome | None:
        return self.decision_outcomes.get(research_run_id)

    def list_decision_outcomes(
        self, symbol: str | None = None, limit: int = 500
    ) -> list[DecisionOutcome]:
        outcomes = list(self.decision_outcomes.values())
        if symbol is not None:
            outcomes = [o for o in outcomes if o.symbol == symbol.strip().upper()]
        return sorted(
            outcomes, key=lambda o: (o.resolution_date, o.trade_date), reverse=True
        )[:limit]

    def save_research_documents(self, documents: list[ResearchDocument]) -> int:
        new = [d for d in documents if d.id not in self.research_documents]
        for document in new:
            self.research_documents[document.id] = document
        return len(new)

    def list_research_documents(
        self,
        symbol: str,
        kind: str,
        as_of: datetime | None = None,
        since: datetime | None = None,
        limit: int = 50,
    ) -> list[ResearchDocument]:
        return filter_documents(
            self.research_documents.values(), symbol, kind, as_of, since, limit
        )

    def list_research_document_symbols(self, kind: str) -> list[str]:
        return sorted(
            {d.symbol for d in self.research_documents.values() if d.kind == kind}
        )

    def save_golden_case(self, case: GoldenCase) -> GoldenCase:
        self.golden_cases[case.id] = case
        return case

    def get_golden_case(self, case_id: str) -> GoldenCase | None:
        return self.golden_cases.get(case_id)

    def list_golden_cases(
        self, status: str | None = None, limit: int = 500
    ) -> list[GoldenCase]:
        return select_golden_cases(self.golden_cases.values(), status, limit)

    def save_eval_run(self, run: EvalRun) -> EvalRun:
        self.eval_runs[run.id] = run
        return run

    def get_eval_run(self, eval_id: str) -> EvalRun | None:
        return self.eval_runs.get(eval_id)

    def list_eval_runs(self, limit: int = 50) -> list[EvalRun]:
        runs = list(self.eval_runs.values())
        return sorted(runs, key=lambda run: run.created_at, reverse=True)[:limit]

    def save_incident(self, incident: Incident) -> Incident:
        self.incidents[incident.id] = incident
        return incident

    def get_incident(self, incident_id: str) -> Incident | None:
        return self.incidents.get(incident_id)

    def list_incidents(
        self, status: str | None = None, limit: int = 100
    ) -> list[Incident]:
        return select_incidents(self.incidents.values(), status, limit)

    def save_triage_case(self, case: TriageCase) -> TriageCase:
        self.triage_cases[case.id] = case
        return case

    def get_triage_case(self, case_id: str) -> TriageCase | None:
        return self.triage_cases.get(case_id)

    def list_triage_cases(
        self, status: str | None = None, limit: int = 500
    ) -> list[TriageCase]:
        return select_golden_cases(self.triage_cases.values(), status, limit)

    def save_desk_question(self, question: DeskQuestion) -> DeskQuestion:
        self.desk_questions[question.id] = question
        return question

    def get_desk_question(self, question_id: str) -> DeskQuestion | None:
        return self.desk_questions.get(question_id)

    def list_desk_questions(self, limit: int = 50) -> list[DeskQuestion]:
        questions = list(self.desk_questions.values())
        return sorted(questions, key=lambda q: q.created_at, reverse=True)[:limit]

    def add_credit_entry(self, entry: CreditEntry) -> bool:
        """Add an entry unless one with its id exists; True when it was added."""
        if entry.id in self.credit_entries:
            return False
        self.credit_entries[entry.id] = entry
        return True

    def list_credit_entries(self) -> list[CreditEntry]:
        return sorted(
            self.credit_entries.values(), key=lambda e: (e.resolution_date, e.id)
        )

    def save_credit_tier(self, state: CreditTierState) -> CreditTierState:
        self.credit_tiers[state.key] = state
        return state

    def get_credit_tier(self, key: str) -> CreditTierState | None:
        return self.credit_tiers.get(key)

    def list_credit_tiers(self) -> list[CreditTierState]:
        return sorted(self.credit_tiers.values(), key=lambda s: s.key)

    def audit(self, event_type: str, **payload) -> None:
        self.audit_events.append(
            {
                "event_type": event_type,
                "payload": payload,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
        )

    def list_audit_events(self) -> list[dict]:
        return list(self.audit_events)


store = InMemoryStore()
