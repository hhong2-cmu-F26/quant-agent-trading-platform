from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel

from .market_data import PriceBar
from .store import (
    bars_as_of,
    filter_documents,
    prepare_price_bar_batch,
    select_golden_cases,
    select_incidents,
)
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
    utc_now,
)

ModelT = TypeVar("ModelT", bound=BaseModel)


class SQLiteStore:
    """Small durable repository for the early agent OS.

    The domain objects are stored as JSON documents. This keeps the first
    persistence layer flexible while the order/risk model is still evolving.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def _init(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS objects (
                    kind TEXT NOT NULL,
                    id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (kind, id)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS audit_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_objects_kind ON objects(kind)")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_events(created_at)"
            )

    def add_agent(self, agent: Agent) -> Agent:
        self._put("agent", agent.id, agent)
        return agent

    def get_agent(self, agent_id: str) -> Agent | None:
        return self._get("agent", agent_id, Agent)

    def list_agents(self) -> list[Agent]:
        return self._list("agent", Agent)

    def add_task(self, task: AgentTask) -> AgentTask:
        self._put("task", task.id, task)
        return task

    def get_task(self, task_id: str) -> AgentTask | None:
        return self._get("task", task_id, AgentTask)

    def list_tasks(self, status: str | None = None, limit: int = 20) -> list[AgentTask]:
        tasks = self._list("task", AgentTask)
        if status is not None:
            tasks = [task for task in tasks if task.status == status]
        return sorted(tasks, key=lambda task: task.created_at)[:limit]

    def list_tasks_for_agent(
        self, agent_id: str, status: str | None = None, limit: int = 20
    ) -> list[AgentTask]:
        tasks = [
            task for task in self._list("task", AgentTask) if task.agent_id == agent_id
        ]
        if status is not None:
            tasks = [task for task in tasks if task.status == status]
        return sorted(tasks, key=lambda task: task.created_at)[:limit]

    def save_task(self, task: AgentTask) -> AgentTask:
        self._put("task", task.id, task)
        return task

    def add_message(self, message: AgentMessage) -> AgentMessage:
        self._put("message", message.id, message)
        return message

    def get_message(self, message_id: str) -> AgentMessage | None:
        return self._get("message", message_id, AgentMessage)

    def list_messages(
        self, unread_only: bool = False, limit: int = 20
    ) -> list[AgentMessage]:
        messages = self._list("message", AgentMessage)
        if unread_only:
            messages = [message for message in messages if not message.read]
        return sorted(messages, key=lambda message: message.created_at)[:limit]

    def list_messages_for_agent(
        self, agent_id: str, unread_only: bool = False, limit: int = 20
    ) -> list[AgentMessage]:
        messages = [
            message
            for message in self._list("message", AgentMessage)
            if message.agent_id == agent_id
        ]
        if unread_only:
            messages = [message for message in messages if not message.read]
        return sorted(messages, key=lambda message: message.created_at)[:limit]

    def save_message(self, message: AgentMessage) -> AgentMessage:
        self._put("message", message.id, message)
        return message

    def add_proposal(self, proposal: OrderProposal) -> OrderProposal:
        self._put("proposal", proposal.id, proposal)
        return proposal

    def get_proposal(self, proposal_id: str) -> OrderProposal | None:
        return self._get("proposal", proposal_id, OrderProposal)

    def list_proposals(
        self, status: str | None = None, limit: int | None = 50
    ) -> list[OrderProposal]:
        proposals = self._list("proposal", OrderProposal)
        if status is not None:
            proposals = [
                proposal for proposal in proposals if proposal.status == status
            ]
        return sorted(
            proposals, key=lambda proposal: proposal.created_at, reverse=True
        )[:limit]

    def save_proposal(self, proposal: OrderProposal) -> OrderProposal:
        self._put("proposal", proposal.id, proposal)
        return proposal

    def save_broker_order(self, snapshot: BrokerOrderSnapshot) -> BrokerOrderSnapshot:
        self._put("broker_order", snapshot.broker_order_id, snapshot)
        return snapshot

    def get_broker_order(self, broker_order_id: str) -> BrokerOrderSnapshot | None:
        return self._get("broker_order", broker_order_id, BrokerOrderSnapshot)

    def list_broker_orders(self, limit: int = 50) -> list[BrokerOrderSnapshot]:
        return sorted(
            self._list("broker_order", BrokerOrderSnapshot),
            key=lambda snapshot: snapshot.observed_at,
            reverse=True,
        )[:limit]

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

    def save_price_bars(self, bars: list[PriceBar]) -> list[PriceBar]:
        normalized = [
            bar.model_copy(update={"symbol": bar.symbol.strip().upper()})
            for bar in bars
        ]
        if not normalized:
            return normalized
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = []
            for symbol in {bar.symbol for bar in normalized}:
                rows = conn.execute(
                    "SELECT payload_json FROM objects WHERE kind = 'price_bar' AND id >= ? AND id < ?",
                    (f"{symbol}:", f"{symbol};"),
                )
                # The range can also include a symbol containing a colon.
                current.extend(
                    bar
                    for bar in (PriceBar.model_validate_json(row[0]) for row in rows)
                    if bar.symbol == symbol
                )
            prepared = prepare_price_bar_batch(current, normalized)
            for bar in prepared:
                self._write_object(conn, "price_bar", self._bar_id(bar), bar)
        return prepared

    def list_price_bars(
        self, symbol: str, limit: int | None = 200, as_of: datetime | None = None
    ) -> list[PriceBar]:
        normalized_symbol = symbol.strip().upper()
        bars = [
            bar
            for bar in self._list("price_bar", PriceBar)
            if bar.symbol.upper() == normalized_symbol
        ]
        return bars_as_of(bars, as_of)[-limit if limit is not None else None :]

    def save_backtest(self, record: BacktestRecord) -> BacktestRecord:
        self._put("backtest", record.id, record)
        return record

    def get_backtest(self, backtest_id: str) -> BacktestRecord | None:
        return self._get("backtest", backtest_id, BacktestRecord)

    def list_backtests(
        self, symbol: str | None = None, limit: int = 50
    ) -> list[BacktestRecord]:
        records = self._list("backtest", BacktestRecord)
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
        self._put("observation", saved.id, saved)
        return saved

    def get_observation(self, observation_id: str) -> ObservationRecord | None:
        return self._get("observation", observation_id, ObservationRecord)

    def list_observations(
        self, status: str | None = None, symbol: str | None = None, limit: int = 50
    ) -> list[ObservationRecord]:
        records = self._list("observation", ObservationRecord)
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
        self._put("daily_report", report.id, report)
        return report

    def get_daily_report(self, report_id: str) -> DailyReviewReport | None:
        return self._get("daily_report", report_id, DailyReviewReport)

    def list_daily_reports(self, limit: int = 50) -> list[DailyReviewReport]:
        return sorted(
            self._list("daily_report", DailyReviewReport),
            key=lambda report: report.generated_at,
            reverse=True,
        )[:limit]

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
        snapshots = self._list("parameter_snapshot", StrategyParameterSnapshot)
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
        self._put("parameter_change", change.id, change)
        return change

    def get_parameter_change(self, change_id: str) -> StrategyParameterChange | None:
        return self._get("parameter_change", change_id, StrategyParameterChange)

    def list_parameter_changes(
        self, strategy_id: str | None = None, status: str | None = None, limit: int = 50
    ) -> list[StrategyParameterChange]:
        changes = self._list("parameter_change", StrategyParameterChange)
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
        self._put("research_run", run.id, run)
        return run

    def get_research_run(self, run_id: str) -> ResearchRun | None:
        return self._get("research_run", run_id, ResearchRun)

    def record_research_plan(
        self, run_id: str, proposal: OrderProposal | None, outcome: str
    ) -> tuple[str | None, bool]:
        """Store a plan and its optional proposal together, preserving any existing proposal."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run = self._read_object(conn, "research_run", run_id, ResearchRun)
            if run is None:
                raise ValueError("research run not found")
            if run.proposal_id:
                return run.proposal_id, False
            run.proposal_id = proposal.id if proposal else None
            run.bridge_outcome = outcome
            if proposal:
                self._write_object(conn, "proposal", proposal.id, proposal)
            self._write_object(conn, "research_run", run_id, run)
            return run.proposal_id, True

    def list_research_runs(
        self, symbol: str | None = None, limit: int = 50
    ) -> list[ResearchRun]:
        runs = self._list("research_run", ResearchRun)
        if symbol is not None:
            runs = [run for run in runs if run.symbol == symbol.strip().upper()]
        return sorted(runs, key=lambda run: run.created_at, reverse=True)[:limit]

    def save_decision_outcome(self, outcome: DecisionOutcome) -> DecisionOutcome:
        self._put("decision_outcome", outcome.research_run_id, outcome)
        return outcome

    def get_decision_outcome(self, research_run_id: str) -> DecisionOutcome | None:
        return self._get("decision_outcome", research_run_id, DecisionOutcome)

    def list_decision_outcomes(
        self, symbol: str | None = None, limit: int = 500
    ) -> list[DecisionOutcome]:
        outcomes = self._list("decision_outcome", DecisionOutcome)
        if symbol is not None:
            outcomes = [o for o in outcomes if o.symbol == symbol.strip().upper()]
        return sorted(
            outcomes, key=lambda o: (o.resolution_date, o.trade_date), reverse=True
        )[:limit]

    def save_research_documents(self, documents: list[ResearchDocument]) -> int:
        saved = 0
        with self._connect() as conn:
            for document in documents:
                cursor = conn.execute(
                    "INSERT OR IGNORE INTO objects (kind, id, payload_json, updated_at) VALUES (?, ?, ?, ?)",
                    (
                        "research_document",
                        document.id,
                        document.model_dump_json(),
                        utc_now().isoformat(),
                    ),
                )
                saved += cursor.rowcount
        return saved

    def list_research_documents(
        self,
        symbol: str,
        kind: str,
        as_of: datetime | None = None,
        since: datetime | None = None,
        limit: int = 50,
    ) -> list[ResearchDocument]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM objects WHERE kind = ? AND id LIKE ?",
                ("research_document", f"{kind}:{symbol.strip().upper()}:%"),
            ).fetchall()
        documents = [
            ResearchDocument.model_validate_json(row["payload_json"]) for row in rows
        ]
        return filter_documents(documents, symbol, kind, as_of, since, limit)

    def list_research_document_symbols(self, kind: str) -> list[str]:
        """Symbols with at least one stored document of ``kind`` (ids are kind:SYMBOL:hash)."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id FROM objects WHERE kind = ? AND id LIKE ?",
                ("research_document", f"{kind}:%"),
            ).fetchall()
        prefix = f"{kind}:"
        return sorted(
            {
                row["id"].split(":")[1]
                for row in rows
                if row["id"].startswith(prefix) and row["id"].count(":") >= 2
            }
        )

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
        runs = self._list("eval_run", EvalRun)
        return sorted(runs, key=lambda run: run.created_at, reverse=True)[:limit]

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
        questions = self._list("desk_question", DeskQuestion)
        return sorted(questions, key=lambda q: q.created_at, reverse=True)[:limit]

    def add_credit_entry(self, entry: CreditEntry) -> bool:
        """Add an entry unless one with its id exists; True when it was added."""
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO objects (kind, id, payload_json, updated_at) VALUES (?, ?, ?, ?)",
                (
                    "credit_entry",
                    entry.id,
                    entry.model_dump_json(),
                    utc_now().isoformat(),
                ),
            )
            return cursor.rowcount == 1

    def save_credit_tier(self, state: CreditTierState) -> CreditTierState:
        self._put("credit_tier", state.key, state)
        return state

    def get_credit_tier(self, key: str) -> CreditTierState | None:
        return self._get("credit_tier", key, CreditTierState)

    def list_credit_tiers(self) -> list[CreditTierState]:
        return sorted(self._list("credit_tier", CreditTierState), key=lambda s: s.key)

    def list_credit_entries(self) -> list[CreditEntry]:
        return sorted(
            self._list("credit_entry", CreditEntry),
            key=lambda e: (e.resolution_date, e.id),
        )

    def audit(self, event_type: str, **payload) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO audit_events (event_type, payload_json, created_at)
                VALUES (?, ?, ?)
                """,
                (event_type, json.dumps(payload, default=str), utc_now().isoformat()),
            )

    def list_audit_events(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT event_type, payload_json, created_at
                FROM audit_events
                ORDER BY id ASC
                """
            ).fetchall()
        return [
            {
                "event_type": row["event_type"],
                "payload": json.loads(row["payload_json"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def _put(self, kind: str, object_id: str, model: BaseModel) -> None:
        with self._connect() as conn:
            self._write_object(conn, kind, object_id, model)

    @staticmethod
    def _write_object(
        conn: sqlite3.Connection, kind: str, object_id: str, model: BaseModel
    ) -> None:
        conn.execute(
            """
            INSERT INTO objects (kind, id, payload_json, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(kind, id) DO UPDATE SET
                payload_json = excluded.payload_json,
                updated_at = excluded.updated_at
            """,
            (kind, object_id, model.model_dump_json(), utc_now().isoformat()),
        )

    def _get(
        self, kind: str, object_id: str, model_type: type[ModelT]
    ) -> ModelT | None:
        with self._connect() as conn:
            return self._read_object(conn, kind, object_id, model_type)

    @staticmethod
    def _read_object(
        conn: sqlite3.Connection, kind: str, object_id: str, model_type: type[ModelT]
    ) -> ModelT | None:
        row = conn.execute(
            "SELECT payload_json FROM objects WHERE kind = ? AND id = ?",
            (kind, object_id),
        ).fetchone()
        if row is None:
            return None
        return model_type.model_validate_json(row["payload_json"])

    def _list(self, kind: str, model_type: type[ModelT]) -> list[ModelT]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM objects WHERE kind = ?",
                (kind,),
            ).fetchall()
        return [model_type.model_validate_json(row["payload_json"]) for row in rows]

    def _bar_id(self, bar: PriceBar) -> str:
        return f"{bar.symbol.upper()}:{bar.timestamp.isoformat()}"
