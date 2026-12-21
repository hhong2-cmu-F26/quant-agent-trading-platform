"""Platform schedule permissions and sticky, operator-reset circuit breakers."""

import os
from datetime import datetime, time, timedelta
from math import isfinite
from threading import RLock
from zoneinfo import ZoneInfo

from ..core.models import AutomationState, IncidentStatus, utc_now
from ..data.files import locked
from ..data.market_calendar import close_hour, is_trading_day

NY = ZoneInfo("America/New_York")
LEVELS = ("manual", "propose", "auto")
_MEMORY_LOCK = RLock()
BREAKERS = frozenset(
    {
        "daily_loss",
        "dispatch",
        "drawdown",
        "failing_runs",
        "reasoning_quality",
        "incident",
        "live_safety",
        "unknown_orders",
        "reconciliation",
        "liveness",
        "mandate",
        "equity_unavailable",
        "halt",
    }
)


def _lock(store):
    path = getattr(store, "path", None)
    return locked(f"{path}.automation") if path else _MEMORY_LOCK


def _save(store, state, event, actor):
    store.transition_automation(state, event, actor)
    return state


def _initialize(store):
    if state := store.automation_state():
        return state
    # The old switch never supplied a named approval or strategy eligibility.
    legacy = os.getenv("TRADING_PLATFORM_ALLOW_AUTO_SUBMIT", "").strip().lower()
    if legacy in {"true", "1", "yes", "on", "false", "0", "no", "off"}:
        return _save(
            store,
            AutomationState(level="propose", reason="legacy flag"),
            "automation_migrated",
            "migration",
        )
    state = AutomationState()
    store.save_automation(state)
    return state


def current(store):
    if state := store.automation_state():
        return state
    with _lock(store):
        return _initialize(store)


def schedule_level(store):
    from ..core.auth import SIMULATED_BROKERS

    level = current(store).level
    broker = os.getenv("TRADING_PLATFORM_BROKER_GATEWAY", "mock").strip().lower()
    if level == "auto" and broker not in SIMULATED_BROKERS:
        trip(store, "mandate")
        return "propose"
    return level


def permits(level, job):
    return level == "auto" or (level == "propose" and job != "execute")


def trip(store, *reasons):
    with _lock(store):
        if _initialize(store).level != "auto":
            return
        state = AutomationState(
            level="propose", reason="breaker", breakers=sorted(set(reasons))
        )
        _save(store, state, "automation_demoted", "breaker")


def change(workflow, body, actor, observed):
    store = workflow.store
    with _lock(store):
        old = _initialize(store)
        if old.level == body.level:
            return old
        raising = LEVELS.index(body.level) > LEVELS.index(old.level)
        if raising and observed != old:
            raise ValueError("automation changed during approval, review current level")
        if raising and not body.approved_by:
            raise ValueError("approved_by is required to raise automation")
        if body.level == "auto":
            if workflow.broker.broker_name not in {"mock", "paper"}:
                raise ValueError("live automation requires registry eligibility")
            if reasons := active(workflow):
                raise ValueError("active breakers: " + ", ".join(reasons))
        state = AutomationState(
            level=body.level, approved_by=body.approved_by, reason=body.reason
        )
        return _save(store, state, "automation_level_changed", actor)


def high(incident):
    return incident.status != IncidentStatus.RESOLVED and (
        incident.severity == "high"
        or incident.kind
        in {"safety_error", "unknown_agent_order", "reconciliation_mismatch"}
    )


def restart(store, stamp):
    local = stamp.astimezone(NY)
    if is_trading_day(local.date()) and time(9, 30) <= local.time() < time(
        close_hour(local.date())
    ):
        trip(store, "liveness")


def quality(store, now):
    from .live_model import research_gate

    gate = research_gate(store, now - timedelta(days=20))
    total = gate["gated"]
    return total >= 10 and 10 * gate["passed"] >= (gate["recent_passed"] + 2) * total


def _window_start(today):
    start = today
    while not is_trading_day(start):
        start -= timedelta(days=1)
    for _ in range(19):
        start -= timedelta(days=1)
        while not is_trading_day(start):
            start -= timedelta(days=1)
    return start


def _marks(events, today):
    for event in events:
        if event["event_type"] in {"portfolio_synced", "automation_equity"}:
            day = datetime.fromisoformat(event["created_at"]).astimezone(NY).date()
            if day <= today:
                yield day, event["payload"].get("equity")


def _valid(value):
    return isinstance(value, (int, float)) and isfinite(value)


def losses(events, now, policy):
    today = now.astimezone(NY).date()
    start = _window_start(today)
    marks = list(_marks(events, today))
    if not marks or not _valid(marks[-1][1]) or marks[-1][1] <= 0:
        return ["equity_unavailable"]
    marks = [(d, v) for d, v in marks if _valid(v) and v > 0]
    baseline = next((v for d, v in reversed(marks) if d < today), marks[0][1])
    latest = marks[-1][1]
    peak = max((v for d, v in marks if d >= start), default=latest)
    reasons = []
    if baseline - latest > policy.max_daily_loss:
        reasons.append("daily_loss")
    if peak > 0 and peak - latest > peak * policy.max_drawdown:
        reasons.append("drawdown")
    return reasons


def _history(events):
    cycles = []
    failed = False
    for e in events:
        if e["event_type"] in {"pipeline_cycle_completed", "pipeline_cycle_aborted"}:
            cycles.append(e["payload"].get("had_error", False))
        if e["event_type"] == "live_safety_checked":
            failed = not e["payload"].get("passed")
    reasons = ["live_safety"] if failed else []
    if len(cycles) >= 2 and all(cycles[-2:]):
        reasons.append("failing_runs")
    return reasons


def check_equity(store, broker):
    if current(store).level == "auto":
        now = utc_now()
        guard = getattr(broker, "automation_mandate", None)
        if not guard:
            trip(store, "mandate")
        elif reasons := _risk(guard, store.automation_events(), now):
            trip(store, *reasons)


def _risk(guard, events, now):
    try:
        guard.check_current()
    except ValueError:
        return ["mandate"]
    if (
        guard.broker.broker_name not in {"mock", "paper"}
        or not guard.policy.max_daily_loss
        or not guard.policy.max_drawdown
    ):
        return ["mandate"]
    return losses(events, now, guard.policy)


def active(workflow):
    from ..broker.halt import HaltGuard
    from .liveness import worker_status

    store = workflow.store
    now = utc_now()
    events = store.automation_events()
    reasons = _history(events) + _risk(workflow.mandate, events, now)
    if quality(store, now):
        reasons.append("reasoning_quality")
    if any(high(i) for i in store.list_incidents(limit=None)):
        reasons.append("incident")
    if worker_status(store)["cycles_blocked"]:
        reasons.append("liveness")
    if HaltGuard(store).status()["halted"]:
        reasons.append("halt")
    return reasons


def evaluate(workflow):
    if current(workflow.store).level == "auto" and (reasons := active(workflow)):
        trip(workflow.store, *reasons)


async def sample(workflow):
    try:
        account = await workflow.broker.get_account()
    except Exception:  # noqa: BLE001 - preserve reconciliation even when account reads fail
        account = None
    if account is None or not _valid(account.equity) or account.equity <= 0:
        workflow.store.audit("automation_equity", equity=None)
        trip(workflow.store, "equity_unavailable")
        return False
    workflow.store.audit("automation_equity", equity=account.equity)
    evaluate(workflow)
    return True
