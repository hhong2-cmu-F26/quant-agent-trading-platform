"""Open incidents for the platform's own failures and queue their diagnosis.

Triggers, each read from what the platform already records:

* a failed worker task (``task_failed``);
* a live-safety error (``safety_error``), with a broker/local position mismatch
  as ``reconciliation_mismatch`` and unknown agent orders as
  ``unknown_agent_order``;
* a broker rejection: a broker order rejected or failed, a proposal whose broker
  review was declined, or a submit that failed (``broker_rejection``);
* an operator's request from the dashboard (``on_demand``).

Repeats of the same problem share an incident while it is open: a failing task
kind with the same error, or the same safety issue code. Each new incident
queues a ``triage.diagnose`` task unless ``TRADING_PLATFORM_TRIAGE_AUTO`` is off.
Nothing here changes an order, a task or a setting.
"""

from __future__ import annotations

import re
import threading
from typing import Any

from ...core.env import env_flag
from ...core.models import (
    CAUSE_CATEGORIES,
    Agent,
    AgentRole,
    AgentTask,
    BrokerOrderStatus,
    Incident,
    IncidentStatus,
    LiveSafetyReport,
    ProposalStatus,
    SafetySeverity,
    utc_now,
)
from ...core.store import Repository

TRIAGE_AGENT_NAME = "triage"
TRIAGE_TASK_PREFIX = "triage."
SAFETY_KINDS = {
    "position_mismatch": "reconciliation_mismatch",
    "unknown_agent_orders": "unknown_agent_order",
}
SCAN_LIMIT = 200
_AGENT_LOCK = threading.Lock()
_VOLATILE = re.compile(r"\b[a-z_]+_[0-9a-f]{8,}\b|\b\d+(?:\.\d+)?\b")


def auto_diagnose_enabled() -> bool:
    return env_flag("TRADING_PLATFORM_TRIAGE_AUTO", True)


def error_signature(error: str | None) -> str:
    """The first line of an error with ids and numbers masked, so repeats match."""
    first = (
        (error or "").strip().splitlines()[0]
        if (error or "").strip()
        else "no error text"
    )
    return _VOLATILE.sub("#", first)[:160]


class IncidentService:
    def __init__(self, store: Repository, auto_diagnose: bool | None = None):
        self.store = store
        self.auto_diagnose = (
            auto_diagnose_enabled() if auto_diagnose is None else auto_diagnose
        )
        # Unresolved incidents, listed once per scan instead of once per candidate.
        self._unresolved: list[Incident] | None = None

    # -- opening -------------------------------------------------------------------

    def open(self, draft: Incident, source: str | None = None) -> tuple[Incident, bool]:
        """The open incident with ``draft``'s fingerprint (seen again), or ``draft``
        saved as a new one. Returns (incident, created)."""
        fingerprint = draft.fingerprint
        now = utc_now()
        unresolved = (
            self._unresolved
            if self._unresolved is not None
            else self._list_unresolved()
        )
        for incident in unresolved:
            if incident.fingerprint == fingerprint:
                if source and source not in incident.sources:
                    incident.sources.append(source)
                    incident.occurrences += 1
                incident.last_seen_at = now
                incident.updated_at = now
                self.store.save_incident(incident)
                return incident, False
        incident = self.store.save_incident(
            draft.model_copy(update={"sources": [source] if source else []})
        )
        self.store.audit(
            "incident_opened",
            incident_id=incident.id,
            kind=incident.kind,
            title=incident.title,
            source=source,
        )
        from ...ops.automation import high, trip

        if high(incident):
            trip(self.store, "incident")
        if self._unresolved is not None:
            self._unresolved.append(incident)
        if self.auto_diagnose:
            self.queue_diagnosis(incident.id)
        return incident, True

    def _list_unresolved(self) -> list[Incident]:
        return [
            i
            for i in self.store.list_incidents(limit=100_000)
            if i.status != IncidentStatus.RESOLVED
        ]

    def on_demand(
        self, title: str, description: str = "", context: dict[str, Any] | None = None
    ) -> Incident:
        """An operator's question about something that looks wrong; always a new incident."""
        title = title.strip()
        if not title:
            raise ValueError("title is required")
        incident = self.store.save_incident(
            Incident(
                kind="on_demand",
                fingerprint=f"on_demand:{utc_now().isoformat()}",
                title=title,
                details={"description": description, **(context or {})},
            )
        )
        self.store.audit(
            "incident_opened", incident_id=incident.id, kind="on_demand", title=title
        )
        return incident

    def queue_diagnosis(self, incident_id: str) -> AgentTask:
        agent = self.triage_agent()
        task = self.store.add_task(
            AgentTask(
                agent_id=agent.id,
                kind="triage.diagnose",
                payload={"incident_id": incident_id},
            )
        )
        self.store.audit(
            "agent_task_created", task_id=task.id, agent_id=agent.id, kind=task.kind
        )
        return task

    def triage_agent(self) -> Agent:
        # The lock stops two threads of one process (API requests, the worker
        # hook) from each registering a triage agent.
        with _AGENT_LOCK:
            for agent in self.store.list_agents():
                if agent.name == TRIAGE_AGENT_NAME:
                    return agent
            agent = self.store.add_agent(
                Agent(name=TRIAGE_AGENT_NAME, role=AgentRole.MONITORING)
            )
            self.store.audit("agent_registered", agent_id=agent.id, role=agent.role)
            return agent

    # -- scanning ------------------------------------------------------------------

    def scan(self) -> list[Incident]:
        """Open incidents for failed tasks and broker rejections not yet seen. Returns new ones."""
        incidents = self.store.list_incidents(limit=100_000)
        seen = {s for incident in incidents for s in incident.sources}
        self._unresolved = [i for i in incidents if i.status != IncidentStatus.RESOLVED]
        try:
            return self._scan(seen)
        finally:
            self._unresolved = None

    def _scan(self, seen: set[str]) -> list[Incident]:
        created: list[Incident] = []
        for draft, source in (
            *self._failed_tasks(),
            *self._rejected_orders(),
            *self._declined_proposals(),
        ):
            if source in seen:
                continue
            seen.add(source)
            incident, new = self.open(draft, source)
            if new:
                created.append(incident)
        if created:
            self.store.audit("incidents_scanned", opened=[i.id for i in created])
        return created

    def _failed_tasks(self) -> list[tuple[Incident, str]]:
        found = []
        failed = self.store.list_tasks(status="failed", limit=100_000)[-SCAN_LIMIT:]
        for task in failed:
            if task.kind.startswith(TRIAGE_TASK_PREFIX):
                continue  # a failed diagnosis must not open an incident of its own
            signature = error_signature(task.error)
            first_line = ((task.error or "").strip() or "no error text").splitlines()[
                0
            ][:160]
            draft = Incident(
                kind="task_failed",
                fingerprint=f"task_failed:{task.kind}:{signature}",
                title=f"{task.kind} failed: {first_line}",
                details={
                    "task_kind": task.kind,
                    "task_id": task.id,
                    "error": task.error,
                    "payload": task.payload,
                },
            )
            found.append((draft, f"task:{task.id}"))
        return found

    def _rejected_orders(self) -> list[tuple[Incident, str]]:
        return [
            (
                Incident(
                    kind="broker_rejection",
                    fingerprint=f"broker_rejection:order:{order.symbol}:{order.status.value}",
                    title=f"Broker {order.status.value} the {order.side.value} order for {order.symbol}",
                    details={
                        "broker_order_id": order.broker_order_id,
                        "proposal_id": order.proposal_id,
                        "symbol": order.symbol,
                        "status": order.status.value,
                    },
                ),
                f"broker_order:{order.broker_order_id}",
            )
            for order in self.store.list_broker_orders(limit=SCAN_LIMIT)
            if order.status in {BrokerOrderStatus.REJECTED, BrokerOrderStatus.FAILED}
        ]

    def _declined_proposals(self) -> list[tuple[Incident, str]]:
        found = []
        for proposal in self.store.list_proposals(limit=SCAN_LIMIT):
            review = proposal.broker_review
            if review is not None and not review.approved:
                draft = Incident(
                    kind="broker_rejection",
                    fingerprint=f"broker_rejection:review:{proposal.symbol}",
                    title=f"Broker review declined the {proposal.side.value} order for {proposal.symbol}",
                    details={
                        "proposal_id": proposal.id,
                        "symbol": proposal.symbol,
                        "warnings": review.warnings,
                    },
                )
                found.append((draft, f"proposal_review:{proposal.id}"))
            elif proposal.status == ProposalStatus.FAILED:
                draft = Incident(
                    kind="broker_rejection",
                    fingerprint=f"broker_rejection:submit:{proposal.symbol}",
                    title=f"Submitting the {proposal.side.value} order for {proposal.symbol} failed",
                    details={"proposal_id": proposal.id, "symbol": proposal.symbol},
                )
                found.append((draft, f"proposal_failed:{proposal.id}"))
        return found

    def record_safety(self, report: LiveSafetyReport) -> list[Incident]:
        """Open (or refresh) an incident per error-severity safety issue. Returns new ones."""
        created = []
        for issue in report.issues:
            if issue.severity != SafetySeverity.ERROR:
                continue
            kind = SAFETY_KINDS.get(issue.code, "safety_error")
            incident, new = self.open(
                Incident(
                    kind=kind,
                    severity="high",
                    fingerprint=f"{kind}:{issue.code}",
                    title=f"Live safety: {issue.message}",
                    details={
                        "code": issue.code,
                        "message": issue.message,
                        "issue_details": issue.details,
                    },
                )
            )
            if new:
                created.append(incident)
        return created

    # -- resolving -----------------------------------------------------------------

    def resolve(
        self,
        incident_id: str,
        category: str,
        cause: str = "",
        resolved_by: str | None = None,
    ) -> Incident:
        """Close an incident with the cause the operator confirmed."""
        if category not in CAUSE_CATEGORIES:
            raise ValueError(f"category must be one of {', '.join(CAUSE_CATEGORIES)}")
        incident = self.store.get_incident(incident_id)
        if incident is None:
            raise ValueError("incident not found")
        if incident.status == IncidentStatus.RESOLVED:
            # Its triage case already holds the confirmed cause.
            raise ValueError("incident is already resolved")
        now = utc_now()
        incident = incident.model_copy(
            update={
                "status": IncidentStatus.RESOLVED,
                "confirmed_category": category,
                "confirmed_cause": cause.strip(),
                "resolved_by": resolved_by,
                "updated_at": now,
            }
        )
        self.store.save_incident(incident)
        self.store.audit(
            "incident_resolved",
            incident_id=incident.id,
            category=category,
            resolved_by=resolved_by,
        )
        from .evals import case_from_incident

        case_from_incident(self.store, incident)
        return incident
