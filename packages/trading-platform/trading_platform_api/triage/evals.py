"""Confirmed incidents as test cases for the triage agent, and their replay.

When an operator resolves a diagnosed incident with a confirmed cause, it becomes
a candidate case holding the tool results the agent saw. Once approved, a replay
runs the agent again on those recorded results (no live records are read) and
scores whether it names the confirmed cause category, how many diagnoses pass
the evidence check, and the tokens used. The same review step as research golden
cases (research/golden.py) keeps a wrong confirmation from becoming ground truth.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from ..models import (
    EvalRun,
    EvalRunStatus,
    GoldenCaseStatus,
    Incident,
    TriageCase,
    utc_now,
)
from ..research.budget import TRIAGE_USAGE_EVENT, BudgetExceeded
from ..store import Repository
from .agent import RecordedResults, TriageAgent

SUITE = "triage"
MAX_CASES = 200


def case_from_incident(store: Repository, incident: Incident) -> TriageCase | None:
    """A candidate case for a resolved incident with a confirmed cause and a diagnosis to replay."""
    if not incident.confirmed_category or not incident.evidence:
        return None
    if any(
        c.incident_id == incident.id for c in store.list_triage_cases(limit=100_000)
    ):
        return None
    case = store.save_triage_case(
        TriageCase(
            incident_id=incident.id,
            kind=incident.kind,
            title=incident.title,
            details=incident.details,
            evidence=incident.evidence,
            confirmed_category=incident.confirmed_category,
            confirmed_cause=incident.confirmed_cause or "",
            original_category=(incident.diagnosis or {}).get("cause_category"),
        )
    )
    store.audit(
        "triage_case_created",
        case_id=case.id,
        incident_id=incident.id,
        confirmed_category=case.confirmed_category,
    )
    return case


def review_triage_case(
    store: Repository,
    case_id: str,
    approve: bool,
    *,
    reviewed_by: str | None = None,
    note: str = "",
) -> TriageCase:
    case = store.get_triage_case(case_id)
    if case is None:
        raise ValueError("triage case not found")
    status = GoldenCaseStatus.APPROVED if approve else GoldenCaseStatus.REJECTED
    case = case.model_copy(
        update={
            "status": status,
            "reviewed_by": reviewed_by,
            "review_note": note,
            "updated_at": utc_now(),
        }
    )
    store.save_triage_case(case)
    store.audit(
        "triage_case_reviewed",
        case_id=case.id,
        status=status.value,
        reviewed_by=reviewed_by,
    )
    return case


def run_triage_eval(agent: TriageAgent, label: str = "") -> EvalRun:
    """Replay every approved triage case and score the named cause against the confirmed one."""
    store = agent.store
    cases = store.list_triage_cases(
        status=GoldenCaseStatus.APPROVED.value, limit=MAX_CASES + 1
    )
    if not cases:
        raise ValueError(
            "no approved triage cases; resolve diagnosed incidents and approve their cases"
        )
    if len(cases) > MAX_CASES:
        raise ValueError(f"over {MAX_CASES} approved triage cases; reject some first")
    record = store.save_eval_run(
        EvalRun(suite=SUITE, label=label or "triage", case_ids=[c.id for c in cases])
    )
    store.audit("triage_eval_started", eval_id=record.id, cases=len(cases))
    rows, stopped = [], None
    for case in cases:
        if stopped:
            rows.append(_row(case, error=f"not run: {stopped}"))
            continue
        guard = agent.guard()
        budget_date = datetime.now(UTC).date().isoformat()
        try:
            result = agent.run(
                case.kind,
                case.title,
                case.details,
                guard=guard,
                recorded=RecordedResults(case.evidence),
            )
        except BudgetExceeded as exc:
            stopped = str(exc)
            rows.append(_row(case, error=f"BudgetExceeded: {exc}"))
            continue
        except Exception as exc:  # noqa: BLE001 - one failed case shouldn't void the rest
            rows.append(_row(case, error=f"{type(exc).__name__}: {exc}"))
            continue
        finally:
            if guard.calls:
                store.audit(
                    TRIAGE_USAGE_EVENT,
                    budget_date=budget_date,
                    eval_id=record.id,
                    **{k: v for k, v in guard.usage().items() if k != "calls"},
                )
        rows.append(_row(case, result=result, tokens=guard.total_tokens))
    record.cases = rows
    record.metrics = summarize(rows)
    record.status = EvalRunStatus.FAILED if stopped else EvalRunStatus.COMPLETED
    record.error = stopped
    record.completed_at = utc_now()
    store.save_eval_run(record)
    store.audit(
        "triage_eval_completed",
        eval_id=record.id,
        status=record.status.value,
        hit_rate=record.metrics["hit_rate"],
        failed=record.metrics["failed_count"],
    )
    return record


def _row(
    case: TriageCase,
    result: dict[str, Any] | None = None,
    tokens: int = 0,
    error: str | None = None,
) -> dict[str, Any]:
    row = {
        "case_id": case.id,
        "incident_id": case.incident_id,
        "kind": case.kind,
        "title": case.title,
        "confirmed_category": case.confirmed_category,
        "original_category": case.original_category,
        "original_hit": (
            case.original_category == case.confirmed_category
            if case.original_category
            else None
        ),
        "category": None,
        "hit": None,
        "gate_passed": None,
        "total_tokens": tokens,
        "error": error,
    }
    if result is not None:
        diagnosis = result.get("diagnosis")
        if diagnosis is None:
            row["error"] = result.get("error") or "no diagnosis"
        else:
            row["category"] = diagnosis.get("cause_category")
            row["hit"] = row["category"] == case.confirmed_category
            row["gate_passed"] = (result.get("gate") or {}).get("passed")
    return row


def _rate(values: list[bool]) -> float | None:
    return sum(values) / len(values) if values else None


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    done = [r for r in rows if r["error"] is None]
    tokens = [r["total_tokens"] for r in done]
    return {
        "case_count": len(rows),
        "completed_count": len(done),
        "failed_count": len(rows) - len(done),
        "hit_rate": _rate([bool(r["hit"]) for r in done]),
        "gate_pass_rate": _rate(
            [bool(r["gate_passed"]) for r in done if r["gate_passed"] is not None]
        ),
        "total_tokens": sum(tokens),
        "mean_tokens": sum(tokens) / len(tokens) if tokens else None,
        "original_hit_rate": _rate(
            [r["original_hit"] for r in rows if r["original_hit"] is not None]
        ),
        "notes": "Hit: the replayed diagnosis named the confirmed cause category. "
        "Replays serve the tool results recorded when the incident was diagnosed.",
    }
