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

    runs = [
        r
        for r in store.list_research_runs(limit=MAX_RUN_SCAN)
        if not is_eval_run(r) and not is_backtest_run(r)
    ]
    proposals = {p.id: p for p in store.list_proposals(limit=None)}
    by_type: dict[str, list[dict[str, Any]]] = {}
    for e in events:
        by_type.setdefault(e["_type"], []).append(e)

    def ids(kind: str, key: str) -> set[str]:
        return {str(e.get(key)) for e in by_type.get(kind, []) if e.get(key)}

    started_ids = ids("research_run_started", "research_run_id")
    finished_ids = ids("research_run_completed", "research_run_id") | ids(
        "research_run_failed", "research_run_id"
    )
    planned_ids = ids("research_bridge_planned", "proposal_id")
    # when each order closed, from the audit log: updated_at moves on later saves
    closed: dict[str, tuple[datetime, str]] = {}
    for e in by_type.get("order_reconciled", []) + by_type.get("order_cancelled", []):
        raw_status = e.get("broker_status") or ""
        status = str(getattr(raw_status, "value", raw_status)).lower()
        if e["_type"] == "order_cancelled":
            status = "cancelled"
        pid = str(e.get("proposal_id"))
        if status in TERMINAL and (pid not in closed or e["_at"] < closed[pid][0]):
            closed[pid] = (e["_at"], status)

    cycle_days = sorted(starts)
    days = []
    day = first
    while day <= today:
        if is_trading_day(day):
            days.append(
                _judge(
                    day,
                    starts,
                    cycle_days,
                    by_type,
                    runs,
                    proposals,
                    started_ids,
                    finished_ids,
                    planned_ids,
                    closed,
                    today,
                )
            )
        day += timedelta(days=1)
    return _summary(days, since, restarts, today)


def _judge(
    day,
    starts,
    cycle_days,
    by_type,
    runs,
    proposals,
    started_ids,
    finished_ids,
    planned_ids,
    closed,
    today,
) -> dict[str, Any]:
    key = day.isoformat()
    row: dict[str, Any] = {"date": key, "verdict": "pass", "failures": [], "review": []}
    start = starts.get(key)
    if start is None:
        if day == today:
            row["verdict"] = "pending"
            row["review"].append("the cycle hasn't run yet today")
        else:
            row["verdict"] = "fail"
            row["failures"].append("no pipeline cycle ran")
        return row
    later = [starts[d] for d in cycle_days if d > key]
    next_start = min(later) if later else None
    window_end = next_start or datetime.max.replace(tzinfo=UTC)

    ended = [
        e
        for t in ("pipeline_cycle_completed", "pipeline_cycle_aborted")
        for e in by_type.get(t, [])
        if str(e.get("trade_date")) == key and start <= e["_at"] < window_end
    ]
    outcome = min(ended, key=lambda e: e["_at"]) if ended else None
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

    mine = [
        r
        for r in runs
        if r.trade_date == key and start <= _time(r.created_at) < window_end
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
        if run.id not in started_ids or (
            run.status != ResearchRunStatus.RUNNING and run.id not in finished_ids
        ):
            row["failures"].append(
                f"run {run.id} is missing its started/finished audit events"
            )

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

    made = [str(p) for p in (outcome or {}).get("proposals") or []]
    row["proposals"] = len(made)
    for proposal_id in made:
        if proposal_id not in planned_ids:
            row["failures"].append(
                f"proposal {proposal_id} has no research_bridge_planned event"
            )
        proposal = proposals.get(proposal_id)
        if (
            proposal is not None
            and proposal.status == ProposalStatus.APPROVED_FOR_EXECUTION
        ):
            row["review"].append(
                f"{proposal.symbol} {proposal.side.value} {proposal.quantity} is approved "
                "for execution: would you have rejected it on sizing, stop or notional?"
            )

    submitted = [
        e for e in by_type.get("order_submitted", []) if start <= e["_at"] < window_end
    ]
    row["submitted"] = len(submitted)
    open_orders = []
    for e in submitted:
        proposal = proposals.get(str(e.get("proposal_id")))
        if proposal is None:
            continue
        when, status = closed.get(proposal.id, (None, None))
        if when is None and proposal.status in (
            ProposalStatus.FILLED,
            ProposalStatus.CANCELLED,
            ProposalStatus.FAILED,
        ):
            # closed without an audit event saying when (older records)
            when, status = _time(proposal.updated_at), proposal.status.value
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
    if row["failures"]:
        row["verdict"] = "fail"
    elif submitted and next_start is None:
        row["verdict"] = "pending"  # its orders are judged when the next cycle starts
    return row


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
