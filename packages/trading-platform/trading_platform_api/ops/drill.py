"""The dry-run drill, scored day by day from the platform's own records (Phase L).

docs/dry-run-drill.md asks for ten trading days in a row that meet its pass
criteria before a live broker is considered. This module reads the audit log,
research runs and proposals and judges each New York trading day:

* **cycle**: a ``pipeline.run_cycle`` started for the day and completed, with the
  live safety check passing at its start. An aborted or missing cycle fails.
* **research**: no run failed on the token budget or time limit
  (``BudgetExceeded``). Other failures are listed for review, not failed: the
  runbook accepts "a failure you understand".
* **audit**: every run has its started and completed/failed events, and every
  proposal the cycle made has a ``research_bridge_planned`` event.
* **orders**: every order submitted after the cycle reached filled or cancelled
  before the next cycle started. Until the next cycle starts the day is pending.

Two criteria stay with the operator: whether you would have rejected any proposal
that reached ``approved_for_execution`` (the report lists them), and whether the
positions match the paper book (the safety check compares broker and local
positions, so a mismatch already fails the cycle).

The count restarts after an approved parameter change, and from ``since`` if
given: restart it by hand after a code or configuration change.

    python -m trading_platform_api.ops.drill [--since YYYY-MM-DD]
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from ..data.market_calendar import is_trading_day
from ..core.models import (
    ProposalStatus,
    ResearchRunStatus,
    is_backtest_run,
    is_eval_run,
)
from ..core.store import Repository

NEW_YORK = ZoneInfo("America/New_York")
REQUIRED_DAYS = 10
LIMIT_ERRORS = ("BudgetExceeded",)
MAX_RUN_SCAN = 100_000
# Broker statuses after which an order is closed.
TERMINAL = {"filled", "cancelled", "canceled", "failed"}


def _time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _market_day(moment: datetime) -> date:
    return moment.astimezone(NEW_YORK).date()


def _events(store: Repository) -> list[dict[str, Any]]:
    out = []
    for event in store.list_audit_events():
        when = _time(event.get("created_at"))
        if when is not None:
            out.append(
                {
                    **(event.get("payload") or {}),
                    "_type": event.get("event_type"),
                    "_at": when,
                }
            )
    return sorted(out, key=lambda e: e["_at"])


@dataclass(frozen=True)
class _Records:
    """What each drill day is judged against, read once for the whole report."""

    starts: dict[str, datetime]  # trade date -> when its first cycle started
    by_type: dict[str, list[dict[str, Any]]]
    runs: list[Any]
    proposals: dict[str, Any]
    started_ids: set[str]
    finished_ids: set[str]
    planned_ids: set[str]
    closed: dict[str, tuple[datetime, str]]  # proposal id -> (when, status) it closed

    def between(
        self, kind: str, start: datetime, end: datetime
    ) -> list[dict[str, Any]]:
        return [e for e in self.by_type.get(kind, []) if start <= e["_at"] < end]


def _ids(by_type: dict[str, list[dict[str, Any]]], kind: str, key: str) -> set[str]:
    return {str(e.get(key)) for e in by_type.get(kind, []) if e.get(key)}


def _closed_orders(
    by_type: dict[str, list[dict[str, Any]]],
) -> dict[str, tuple[datetime, str]]:
    """When each order closed, from the audit log: updated_at moves on later saves."""
    closed: dict[str, tuple[datetime, str]] = {}
    for e in by_type.get("order_reconciled", []) + by_type.get("order_cancelled", []):
        raw_status = e.get("broker_status") or ""
        status = str(getattr(raw_status, "value", raw_status)).lower()
        if e["_type"] == "order_cancelled":
            status = "cancelled"
        pid = str(e.get("proposal_id"))
        if status in TERMINAL and (pid not in closed or e["_at"] < closed[pid][0]):
            closed[pid] = (e["_at"], status)
    return closed


def _read_records(
    store: Repository,
    events: list[dict[str, Any]],
    starts: dict[str, datetime],
) -> _Records:
    by_type: dict[str, list[dict[str, Any]]] = {}
    for e in events:
        by_type.setdefault(e["_type"], []).append(e)
    return _Records(
        starts=starts,
        by_type=by_type,
        runs=[
            r
            for r in store.list_research_runs(limit=MAX_RUN_SCAN)
            if not is_eval_run(r) and not is_backtest_run(r)
        ],
        proposals={p.id: p for p in store.list_proposals(limit=None)},
        started_ids=_ids(by_type, "research_run_started", "research_run_id"),
        finished_ids=_ids(by_type, "research_run_completed", "research_run_id")
        | _ids(by_type, "research_run_failed", "research_run_id"),
        planned_ids=_ids(by_type, "research_bridge_planned", "proposal_id"),
        closed=_closed_orders(by_type),
    )


def judge_days(
    store: Repository, since: date | None = None, now: datetime | None = None
) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    today = _market_day(now)
    events = _events(store)

    starts: dict[str, datetime] = {}
    for e in events:
        if e["_type"] == "pipeline_cycle_started" and e.get("trade_date"):
            starts.setdefault(str(e["trade_date"]), e["_at"])
    restarts = [
        _market_day(e["_at"])
        for e in events
        if e["_type"] == "parameter_change_approved"
    ]
    first = since or (min(date.fromisoformat(d) for d in starts) if starts else None)
    if first is None:
        return _summary([], since, restarts, today)

    records = _read_records(store, events, starts)
    days = []
    day = first
    while day <= today:
        if is_trading_day(day):
            days.append(_judge(day, records, today))
        day += timedelta(days=1)
    return _summary(days, since, restarts, today)


def _judge(day: date, records: _Records, today: date) -> dict[str, Any]:
    """One trading day's row: each criterion adds its failures and review notes."""
    key = day.isoformat()
    row: dict[str, Any] = {"date": key, "verdict": "pass", "failures": [], "review": []}
    start = records.starts.get(key)
    if start is None:
        if day == today:
            row["verdict"] = "pending"
            row["review"].append("the cycle hasn't run yet today")
        else:
            row["verdict"] = "fail"
            row["failures"].append("no pipeline cycle ran")
        return row
    later = [at for d, at in records.starts.items() if d > key]
    cycle = _Cycle(key, start, min(later) if later else None)

    outcome = _cycle_outcome(records, cycle)
    _check_cycle(row, outcome)
    mine = _check_runs(row, records, cycle)
    _check_unresearched(row, outcome, mine)
    _check_proposals(row, records, outcome)
    submitted = _check_orders(row, records, cycle)
    if row["failures"]:
        row["verdict"] = "fail"
    elif submitted and cycle.next_start is None:
        row["verdict"] = "pending"  # its orders are judged when the next cycle starts
    return row


@dataclass(frozen=True)
class _Cycle:
    """One day's cycle: its trade date, when it started, and when the next began."""

    key: str
    start: datetime
    next_start: datetime | None

    @property
    def window_end(self) -> datetime:
        """The day's events run until the next cycle starts, or forever."""
        return self.next_start or datetime.max.replace(tzinfo=UTC)


def _cycle_outcome(records: _Records, cycle: _Cycle) -> dict[str, Any] | None:
    """The first completed or aborted event of the day's cycle, or None."""
    ended = [
        e
        for t in ("pipeline_cycle_completed", "pipeline_cycle_aborted")
        for e in records.between(t, cycle.start, cycle.window_end)
        if str(e.get("trade_date")) == cycle.key
    ]
    return min(ended, key=lambda e: e["_at"]) if ended else None


def _check_cycle(row: dict[str, Any], outcome: dict[str, Any] | None) -> None:
    row["cycle"] = (
        None if outcome is None else outcome["_type"].removeprefix("pipeline_cycle_")
    )
    if outcome is None:
        row["failures"].append("the cycle started but never completed")
    elif outcome["_type"] == "pipeline_cycle_aborted":
        issues = ", ".join(outcome.get("issues") or []) or "no issues listed"
        row["failures"].append(f"the cycle aborted: {outcome.get('reason')} ({issues})")
    elif "safety_passed" not in outcome:
        row["failures"].append(
            "the cycle recorded no safety result (it ran before the drill report "
            "existed); count the drill with --since from a later day"
        )
    elif outcome.get("safety_passed") is False:
        issues = ", ".join(outcome.get("safety_issues") or [])
        row["failures"].append(f"the live safety check reported errors: {issues}")


def _check_runs(row: dict[str, Any], records: _Records, cycle: _Cycle) -> list[Any]:
    """The day's research runs: limit failures fail, other failures are reviewed."""
    mine = [
        r
        for r in records.runs
        if r.trade_date == cycle.key
        and cycle.start <= _time(r.created_at) < cycle.window_end
    ]
    row["runs"] = len(mine)
    row["tokens"] = sum(int((r.usage or {}).get("total_tokens") or 0) for r in mine)
    for run in mine:
        if run.status == ResearchRunStatus.FAILED:
            note = f"{run.symbol}: {run.error}"
            if any(marker in (run.error or "") for marker in LIMIT_ERRORS):
                row["failures"].append(f"run failed on a budget or time limit: {note}")
            else:
                row["review"].append(f"run failed: {note}")
        if run.id not in records.started_ids or (
            run.status != ResearchRunStatus.RUNNING
            and run.id not in records.finished_ids
        ):
            row["failures"].append(
                f"run {run.id} is missing its started/finished audit events"
            )
    return mine


def _check_unresearched(
    row: dict[str, Any], outcome: dict[str, Any] | None, mine: list[Any]
) -> None:
    researched = {r.symbol for r in mine}
    missing = sorted(
        s for s in ((outcome or {}).get("ratings") or {}) if s not in researched
    )
    if missing:
        row["review"].append(
            "no research run was saved for: "
            + ", ".join(missing)
            + " (it failed before the run started; see the cycle's task result)"
        )


def _check_proposals(
    row: dict[str, Any], records: _Records, outcome: dict[str, Any] | None
) -> None:
    made = [str(p) for p in (outcome or {}).get("proposals") or []]
    row["proposals"] = len(made)
    for proposal_id in made:
        if proposal_id not in records.planned_ids:
            row["failures"].append(
                f"proposal {proposal_id} has no research_bridge_planned event"
            )
        proposal = records.proposals.get(proposal_id)
        if (
            proposal is not None
            and proposal.status == ProposalStatus.APPROVED_FOR_EXECUTION
        ):
            row["review"].append(
                f"{proposal.symbol} {proposal.side.value} {proposal.quantity} is approved "
                "for execution: would you have rejected it on sizing, stop or notional?"
            )


def _closed_at(records: _Records, proposal: Any) -> tuple[datetime | None, str | None]:
    when, status = records.closed.get(proposal.id, (None, None))
    if when is None and proposal.status in (
        ProposalStatus.FILLED,
        ProposalStatus.CANCELLED,
        ProposalStatus.FAILED,
    ):
        # closed without an audit event saying when (older records)
        return _time(proposal.updated_at), proposal.status.value
    return when, status


def _check_orders(
    row: dict[str, Any], records: _Records, cycle: _Cycle
) -> list[dict[str, Any]]:
    """Orders submitted after the cycle must close before the next cycle starts."""
    next_start = cycle.next_start
    submitted = records.between("order_submitted", cycle.start, cycle.window_end)
    row["submitted"] = len(submitted)
    open_orders = []
    for e in submitted:
        proposal = records.proposals.get(str(e.get("proposal_id")))
        if proposal is None:
            continue
        when, status = _closed_at(records, proposal)
        if when is None or (next_start is not None and when > next_start):
            open_orders.append(
                f"{proposal.symbol} ({proposal.id}, {proposal.status.value})"
            )
        elif status == "failed":
            row["review"].append(
                f"{proposal.symbol} ({proposal.id}) was rejected by the broker: why?"
            )
    if open_orders:
        if next_start is None:
            row["review"].append("orders not settled yet: " + ", ".join(open_orders))
        else:
            row["failures"].append(
                "orders not filled or cancelled before the next cycle: "
                + ", ".join(open_orders)
            )
    return submitted


def _summary(days, since, restarts, today) -> dict[str, Any]:
    streak, streak_start, previous = 0, None, None
    for row in days:
        day = date.fromisoformat(row["date"])
        # a change approved on or after the last judged day, before this one, restarts the count
        if previous is not None and any(previous <= r < day for r in restarts):
            streak, streak_start = 0, None
        previous = day
        if row["verdict"] == "pass":
            streak += 1
            streak_start = streak_start or day
        elif row["verdict"] == "fail":
            streak, streak_start = 0, None
    return {
        "as_of": today.isoformat(),
        "since": since.isoformat() if since else None,
        "required_days": REQUIRED_DAYS,
        "streak": streak,
        "streak_start": streak_start.isoformat() if streak_start else None,
        "passed": streak >= REQUIRED_DAYS,
        "parameter_changes": [r.isoformat() for r in restarts],
        "days": days,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--since", help="count the drill from this date (YYYY-MM-DD)")
    args = parser.parse_args(argv)
    from ..broker.mcp.reply_check import repository_from_env

    report = judge_days(
        repository_from_env(), date.fromisoformat(args.since) if args.since else None
    )
    for row in report["days"]:
        print(
            f"{row['date']}  {row['verdict'].upper():8} runs={row.get('runs', 0)} "
            f"tokens={row.get('tokens', 0)} proposals={row.get('proposals', 0)} "
            f"submitted={row.get('submitted', 0)}"
        )
        for failure in row["failures"]:
            print(f"    FAIL   {failure}")
        for note in row["review"]:
            print(f"    REVIEW {note}")
    print(
        f"streak: {report['streak']} of {report['required_days']} trading days"
        + (" - drill passed" if report["passed"] else "")
    )
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
