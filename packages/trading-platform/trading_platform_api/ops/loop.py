"""New York session snapshots shared by the dashboard and daily review."""

from datetime import datetime, time, timedelta, UTC
from decimal import Decimal
from ..core.models import utc_now
from .automation import current, permits, NY, active
from .scheduler import ScheduleConfig


def _orders(store, day):
    orders = []
    pending = []
    for p in store.list_proposals(limit=None):
        checks = p.execution_policy.checks if p.execution_policy else {}
        stamp = p.dispatch_reserved_at
        if stamp and p.automatic_notional and stamp.astimezone(NY).date() == day:
            orders.append(
                {
                    "id": p.id,
                    "symbol": p.symbol,
                    "notional": p.automatic_notional,
                    "submitted": bool(p.execution),
                    "checks": checks,
                }
            )
        elif (
            p.status in {"broker_reviewed", "approved_for_execution"}
            and not stamp
            and not checks.get("paper_automatic")
        ):
            pending.append(p.id)
    return orders, pending


def day_summary(store, day):
    start = datetime.combine(day, time.min, tzinfo=NY)
    events = [
        e
        for e in store.audit_since(0, start.astimezone(UTC))
        if datetime.fromisoformat(e["created_at"]) < start + timedelta(days=1)
    ]
    jobs = [
        {
            "name": t.payload["schedule_job"],
            "status": (t.result or {}).get("skipped", t.status),
            "at": t.created_at.astimezone(NY).strftime("%H:%M"),
        }
        for t in store.list_tasks(limit=None)
        if t.payload.get("schedule_date") == day.isoformat()
        and t.payload.get("schedule_job")
    ]
    orders, pending = _orders(store, day)
    used = sum(Decimal(str(o["notional"])) for o in orders)
    return {
        "day": day.isoformat(),
        "jobs": jobs,
        "automatic": orders,
        "used": float(used),
        "trips": [
            e["payload"].get("breakers", [])
            for e in events
            if e["event_type"] == "automation_demoted"
        ],
        "held": [
            e["payload"] for e in events if e["event_type"] == "automatic_order_held"
        ],
        "waiting": {}
        if day != utc_now().astimezone(NY).date()
        else {
            "orders": pending,
            "tiers": [t.key for t in store.list_credit_tiers() if t.pending_tier],
            "parameters": [
                p.id
                for p in store.list_parameter_changes(status="proposed", limit=None)
            ],
        },
    }


def upcoming(now, level):
    if level == "manual":
        return []
    config = ScheduleConfig.from_env()
    slots = set()
    for offset in range(9):
        start = (now + timedelta(days=offset)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        for quarter in range(38, 65):
            for job in config.jobs(start + timedelta(minutes=quarter * 15)):
                at = datetime.combine(start.date(), job.at, tzinfo=NY)
                if (
                    at > now
                    and permits(level, job.name)
                    and (not job.until or job.at < job.until)
                ):
                    slots.add((at, job.name))
        if len(slots) >= 8:
            break
    return [
        {"at": at.strftime("%a %H:%M"), "name": name} for at, name in sorted(slots)[:8]
    ]


def overview(wf):
    now = utc_now().astimezone(NY)
    level = current(wf.store)
    limits = wf.mandate.policy
    return {
        **level.model_dump(mode="json"),
        **day_summary(wf.store, now.date()),
        "active": active(wf),
        "broker": wf.broker.broker_name,
        "next": upcoming(now, level.level),
        "limits": {
            k: getattr(limits, k, None)
            for k in (
                "max_daily_loss",
                "max_drawdown",
                "max_auto_order_notional",
                "max_auto_daily_notional",
                "max_trades_per_day",
            )
        },
    }
