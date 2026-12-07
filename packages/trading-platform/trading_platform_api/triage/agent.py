"""The triage agent: diagnose an incident from the platform's own records.

The agent gets read-only tools over the audit log, task records and errors,
proposals and broker orders, stored bars and documents, the live safety report
and the worker's log. Every tool result is kept as numbered evidence (``E1``,
``E2``, ...), the incident itself being ``E1``. Its diagnosis names a likely
cause from a fixed set of categories, a suggested next step, and claims that cite
the evidence; code checks those claims under the K.1 rules (research/evidence.py).

The agent changes nothing. A suggested step such as "cancel the stale order" is
for the operator to take.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool
from pydantic import BaseModel, Field

from ..models import (
    CAUSE_CATEGORIES,
    Incident,
    IncidentStatus,
    LiveSafetyReport,
    utc_now,
)
from ..store import Repository
from ..research.agents.turn import _as_text
from ..research.budget import (
    TRIAGE_USAGE_EVENT,
    BudgetExceeded,
    RunGuard,
    tokens_spent_today,
)
from ..research.evidence import (
    EvidenceLedger,
    GateConfig,
    check_claims,
    label,
    with_evidence,
)
from ..research.schemas import Claim
from ..research.structured import bind_structured, invoke_structured

logger = logging.getLogger(__name__)

CauseCategory = Literal[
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
]
assert set(CauseCategory.__args__) == set(CAUSE_CATEGORIES)  # type: ignore[attr-defined]

NEXT_STEP_ACTIONS = (
    "reingest_bars",
    "resign_in_robinhood",
    "cancel_order",
    "sync_portfolio",
    "sync_broker_orders",
    "rerun_task",
    "adjust_settings",
    "investigate",
    "none",
)
MAX_TOOL_ROUNDS = 6
MAX_ROWS = 50
MAX_LOG_LINES = 400


class TriageDiagnosis(BaseModel):
    """What the triage agent concludes about one incident."""

    likely_cause: str = Field(
        description="The most likely cause, in one or two sentences."
    )
    cause_category: CauseCategory = Field(description="The category of that cause.")
    next_step: str = Field(
        description="The one thing the operator should do next, concretely (which symbol, order or task)."
    )
    next_step_action: Literal[
        "reingest_bars",
        "resign_in_robinhood",
        "cancel_order",
        "sync_portfolio",
        "sync_broker_orders",
        "rerun_task",
        "adjust_settings",
        "investigate",
        "none",
    ] = Field(description="The kind of that step.")
    confidence: Literal["low", "medium", "high"] = Field(
        description="How sure the evidence makes you; low when the evidence doesn't settle it."
    )
    claims: list[Claim] = Field(
        default_factory=list,
        description=(
            "The facts the diagnosis rests on, each citing the evidence ids it comes from, "
            "with figures and dates written as the evidence gives them."
        ),
    )


SYSTEM_PROMPT = (
    "You are the platform's triage agent. Something went wrong on an automated trading "
    "platform and you diagnose it from the platform's own records. You can only read: you "
    "cannot place, cancel or change anything, and the operator acts on your advice.\n\n"
    "The incident is evidence [E1]. Use the tools to look at what it points to: the failing "
    "task and its error, the audit log around it, the proposal and broker orders involved, "
    "whether market data is stored and fresh, the safety report and the worker's log. Each tool "
    "result carries an evidence id; cite it next to any fact you take from it, and copy figures "
    "and dates as the tool gave them. Stop calling tools once you know enough. Then say what "
    "most likely caused the incident and the one next step that fixes it or finds out more. If "
    "the records don't settle it, say so and set a low confidence."
)
FINAL_PROMPT = (
    "Give your diagnosis now. Categories: "
    + ", ".join(CAUSE_CATEGORIES)
    + ". Every claim must cite evidence ids from this list:\n{index}"
)


def _json(rows: Any) -> str:
    return json.dumps(rows, indent=1, default=str)


def _clip(limit: int) -> int:
    return max(1, min(int(limit or 1), MAX_ROWS))


class RecordedResults:
    """Tool results captured in an earlier diagnosis, served again by a replay."""

    def __init__(self, evidence: list[dict[str, Any]]):
        self.items = [e for e in evidence if e.get("tool") != "get_incident"]

    def serve(self, name: str, args: dict[str, Any]) -> str:
        wanted = {k: v for k, v in args.items() if v not in ("", None)}
        same_tool = [e for e in self.items if e.get("tool") == name]
        for item in same_tool:
            recorded = {
                k: v for k, v in (item.get("args") or {}).items() if v not in ("", None)
            }
            if recorded == wanted:
                return item["text"]
        if same_tool:
            return (
                f"<replay: no result was recorded for these arguments; the recorded "
                f"{name} result was>\n{same_tool[0]['text']}"
            )
        return f"<{name}: unavailable in this replay; the original diagnosis didn't call it>"


def build_tools(
    store: Repository,
    safety_report: Callable[[], LiveSafetyReport] | None = None,
    log_path: str | Path | None = None,
    recorded: RecordedResults | None = None,
) -> list:
    """The triage agent's read-only tools; with ``recorded`` they serve a past diagnosis's results."""

    def serve(name: str, args: dict[str, Any], live: Callable[[], str]) -> str:
        if recorded is not None:
            return recorded.serve(name, args)
        try:
            return live()
        except Exception as exc:  # noqa: BLE001 - a tool error is evidence, not a crash
            return f"<{name} failed: {type(exc).__name__}: {exc}>"

    @tool
    def get_audit_events(
        event_type: str = "", contains: str = "", limit: int = 30
    ) -> str:
        """Recent audit log events, newest first. Filter by exact event_type and/or text the event contains
        (for example a task, proposal or order id)."""

        def live() -> str:
            events = list(reversed(store.list_audit_events()))
            if event_type:
                events = [e for e in events if e.get("event_type") == event_type]
            if contains:
                events = [e for e in events if contains in json.dumps(e, default=str)]
            return (
                _json(events[: _clip(limit)])
                if events
                else "<no matching audit events>"
            )

        return serve(
            "get_audit_events",
            {"event_type": event_type, "contains": contains, "limit": limit},
            live,
        )

    @tool
    def get_tasks(status: str = "failed", kind: str = "", limit: int = 20) -> str:
        """Worker tasks with a status (pending, running, completed, failed), newest first, with errors."""

        def live() -> str:
            tasks = store.list_tasks(status=status or None, limit=100_000)
            if kind:
                tasks = [t for t in tasks if t.kind == kind]
            rows = [
                t.model_dump(mode="json", exclude={"result"}) for t in reversed(tasks)
            ][: _clip(limit)]
            return (
                _json(rows)
                if rows
                else f"<no {status or ''} tasks{f' of kind {kind}' if kind else ''}>"
            )

        return serve(
            "get_tasks", {"status": status, "kind": kind, "limit": limit}, live
        )

    @tool
    def get_task(task_id: str) -> str:
        """One worker task in full: payload, status, result and error."""

        def live() -> str:
            task = store.get_task(task_id.strip())
            return (
                _json(task.model_dump(mode="json")) if task else f"<no task {task_id}>"
            )

        return serve("get_task", {"task_id": task_id}, live)

    @tool
    def get_proposals(symbol: str = "", proposal_id: str = "", limit: int = 20) -> str:
        """Order proposals (newest first) with their risk, broker review, policy and execution results."""

        def live() -> str:
            if proposal_id:
                found = store.get_proposal(proposal_id.strip())
                return (
                    _json(found.model_dump(mode="json"))
                    if found
                    else f"<no proposal {proposal_id}>"
                )
            rows = store.list_proposals(limit=10_000)
            if symbol:
                rows = [p for p in rows if p.symbol == symbol.strip().upper()]
            rows = sorted(rows, key=lambda p: p.updated_at, reverse=True)[
                : _clip(limit)
            ]
            return (
                _json([p.model_dump(mode="json") for p in rows])
                if rows
                else "<no proposals>"
            )

        return serve(
            "get_proposals",
            {"symbol": symbol, "proposal_id": proposal_id, "limit": limit},
            live,
        )

    @tool
    def get_broker_orders(symbol: str = "", limit: int = 20) -> str:
        """Broker order snapshots as last synced: status, quantities, fill price and the broker's raw reply."""

        def live() -> str:
            rows = store.list_broker_orders(limit=10_000)
            if symbol:
                rows = [o for o in rows if o.symbol == symbol.strip().upper()]
            rows = rows[: _clip(limit)]
            return (
                _json([o.model_dump(mode="json") for o in rows])
                if rows
                else "<no broker orders>"
            )

        return serve("get_broker_orders", {"symbol": symbol, "limit": limit}, live)

    @tool
    def get_price_bars(symbol: str, limit: int = 10) -> str:
        """The latest stored daily bars of a symbol and how many are stored, to judge missing or stale data."""

        def live() -> str:
            bars = store.list_price_bars(symbol.strip().upper(), limit=100_000)
            if not bars:
                return f"<no stored bars for {symbol.upper()}>"
            rows = [
                {
                    "date": b.timestamp.date().isoformat(),
                    "close": b.close,
                    "volume": b.volume,
                }
                for b in bars[-_clip(limit) :]
            ]
            today = datetime.now(UTC).date().isoformat()
            return f"stored bars: {len(bars)}; latest: {rows[-1]['date']}; today (UTC): {today}\n{_json(rows)}"

        return serve("get_price_bars", {"symbol": symbol, "limit": limit}, live)

    @tool
    def get_documents(symbol: str, kind: str = "news", limit: int = 10) -> str:
        """Stored news or fundamentals documents of a symbol, newest first (titles and dates)."""

        def live() -> str:
            docs = store.list_research_documents(
                symbol.strip().upper(), kind, limit=_clip(limit)
            )
            rows = [
                {
                    "title": d.title,
                    "source": d.source,
                    "published_at": d.published_at,
                    "fetched_at": d.fetched_at,
                }
                for d in docs
            ]
            return (
                _json(rows)
                if rows
                else f"<no stored {kind} documents for {symbol.upper()}>"
            )

        return serve(
            "get_documents", {"symbol": symbol, "kind": kind, "limit": limit}, live
        )

    @tool
    def get_safety_report() -> str:
        """Run the live safety check now and return its issues and checks."""

        def live() -> str:
            if safety_report is None:
                return "<get_safety_report: unavailable here>"
            return _json(safety_report().model_dump(mode="json"))

        return serve("get_safety_report", {}, live)

    @tool
    def get_worker_log(contains: str = "", lines: int = 100) -> str:
        """The last lines of the worker's log file, optionally only lines containing some text."""

        def live() -> str:
            path = Path(log_path) if log_path else None
            if path is None or not path.exists():
                return "<worker log: no log file is configured (TRADING_PLATFORM_WORKER_LOG)>"
            text = path.read_text(encoding="utf-8", errors="replace").splitlines()
            if contains:
                text = [line for line in text if contains in line]
            count = max(1, min(int(lines or 1), MAX_LOG_LINES))
            return "\n".join(text[-count:]) or "<no matching log lines>"

        return serve("get_worker_log", {"contains": contains, "lines": lines}, live)

    return [
        get_audit_events,
        get_tasks,
        get_task,
        get_proposals,
        get_broker_orders,
        get_price_bars,
        get_documents,
        get_safety_report,
        get_worker_log,
    ]


def incident_text(
    kind: str, title: str, details: dict[str, Any], created_at: Any = None
) -> str:
    return _json(
        {"kind": kind, "title": title, "opened_at": created_at, "details": details}
    )


class TriageAgent:
    def __init__(
        self,
        store: Repository,
        llm: Callable[[], Any],
        *,
        max_run_seconds: float | None = None,
        daily_token_budget: int | None = None,
        safety_report: Callable[[], LiveSafetyReport] | None = None,
        log_path: str | Path | None = None,
        gate_config: GateConfig | None = None,
        max_tool_rounds: int = MAX_TOOL_ROUNDS,
    ):
        self.store = store
        self._llm = llm
        self.max_run_seconds = max_run_seconds
        self.daily_token_budget = daily_token_budget
        self.safety_report = safety_report
        self.log_path = (
            log_path
            if log_path is not None
            else os.getenv("TRADING_PLATFORM_WORKER_LOG")
        )
        self.gate_config = gate_config or GateConfig.from_env()
        self.max_tool_rounds = max_tool_rounds

    def guard(self) -> RunGuard:
        spent = (
            tokens_spent_today(self.store) if self.daily_token_budget is not None else 0
        )
        return RunGuard(
            self.max_run_seconds, self.daily_token_budget, spent_before=spent
        )

    def diagnose(self, incident_id: str) -> Incident:
        """Diagnose a stored incident and save the result on it."""
        incident = self.store.get_incident(incident_id)
        if incident is None:
            raise ValueError("incident not found")
        guard = self.guard()
        budget_date = datetime.now(UTC).date().isoformat()
        try:
            result = self.run(
                incident.kind,
                incident.title,
                incident.details,
                incident.created_at,
                guard=guard,
            )
        except BudgetExceeded as exc:
            result = {
                "diagnosis": None,
                "error": f"BudgetExceeded: {exc}",
                "evidence": [],
                "gate": None,
            }
        except Exception as exc:  # noqa: BLE001 - shown on the incident instead of lost
            logger.warning("triage of %s failed: %s", incident.id, exc)
            result = {
                "diagnosis": None,
                "error": f"{type(exc).__name__}: {exc}",
                "evidence": [],
                "gate": None,
            }
        finally:
            if guard.calls:
                self.store.audit(
                    TRIAGE_USAGE_EVENT,
                    budget_date=budget_date,
                    incident_id=incident.id,
                    **{k: v for k, v in guard.usage().items() if k != "calls"},
                )
        now = utc_now()
        incident = (self.store.get_incident(incident_id) or incident).model_copy(
            update={
                "diagnosis": result["diagnosis"],
                "diagnosis_error": result["error"],
                "evidence": result["evidence"],
                "evidence_gate": result["gate"],
                "usage": {k: v for k, v in guard.usage().items() if k != "calls"},
                "diagnosed_at": now,
                "updated_at": now,
            }
        )
        if incident.status == IncidentStatus.OPEN and result["diagnosis"] is not None:
            incident.status = IncidentStatus.DIAGNOSED
        self.store.save_incident(incident)
        self.store.audit(
            "incident_diagnosed",
            incident_id=incident.id,
            cause_category=(result["diagnosis"] or {}).get("cause_category"),
            evidence_gate_passed=(result["gate"] or {}).get("passed"),
            error=result["error"],
        )
        return incident

    def run(
        self,
        kind: str,
        title: str,
        details: dict[str, Any],
        created_at: Any = None,
        *,
        guard: RunGuard | None = None,
        recorded: RecordedResults | None = None,
    ) -> dict[str, Any]:
        """One diagnosis: {diagnosis, error, evidence, gate}. ``recorded`` replays past tool results."""
        guard = guard or self.guard()
        ledger = EvidenceLedger()
        incident_id = ledger.add(
            "get_incident", {}, incident_text(kind, title, details, created_at)
        )
        tools = with_evidence(
            build_tools(self.store, self.safety_report, self.log_path, recorded), ledger
        )
        by_name = {t.name: t for t in tools}
        llm = self._llm()
        config = {"callbacks": [guard]}
        messages: list[Any] = [
            SystemMessage(content=SYSTEM_PROMPT),
            HumanMessage(
                content=label(incident_id, "get_incident", ledger.get(incident_id).text)
            ),
        ]
        bound = llm.bind_tools(tools)
        for _ in range(self.max_tool_rounds):
            reply = bound.invoke(messages, config=config)
            messages.append(reply)
            if not getattr(reply, "tool_calls", None):
                break
            for call in reply.tool_calls:
                chosen = by_name.get(call["name"])
                output = (
                    chosen.invoke(call.get("args") or {})
                    if chosen is not None
                    else f"<no tool named {call['name']}>"
                )
                messages.append(
                    ToolMessage(
                        content=str(output), tool_call_id=call["id"], name=call["name"]
                    )
                )

        transcript = _as_text(messages)
        prompt = transcript + [
            HumanMessage(content=FINAL_PROMPT.format(index=ledger.index()))
        ]
        structured = bind_structured(llm, TriageDiagnosis, "Triage")
        diagnosis = invoke_structured(
            structured.with_config(config) if structured else None, prompt, "Triage"
        )
        evidence = [item.as_dict() for item in ledger.items()]
        if diagnosis is None:
            return {
                "diagnosis": None,
                "error": "the model returned no structured diagnosis",
                "evidence": evidence,
                "gate": None,
            }
        if isinstance(diagnosis, dict):
            diagnosis = TriageDiagnosis.model_validate(diagnosis)
        data = diagnosis.model_dump(mode="json")
        gate = check_claims(data["claims"], ledger, self.gate_config)
        return {"diagnosis": data, "error": None, "evidence": evidence, "gate": gate}
