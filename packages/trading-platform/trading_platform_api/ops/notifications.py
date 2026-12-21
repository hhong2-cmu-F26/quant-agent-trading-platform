"""One-way operator notifications. Only fixed text, dates and counts leave the worker."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from datetime import UTC, datetime, timedelta
from threading import Event, Thread
from typing import Protocol

from ..broker.halt import HaltGuard
from ..broker.oversight import OversightConfig
from ..core.models import ProposalStatus, utc_now
from .email_channel import EmailChannel, dashboard_origin

logger = logging.getLogger(__name__)
POLL_SECONDS = 30


class Channel(Protocol):
    def send(self, text: str) -> None: ...


def _utc(stamp):
    return stamp.astimezone(UTC) if stamp.tzinfo else stamp.replace(tzinfo=UTC)


def _deadline(deadline, now):
    if deadline is None:
        return "No deadline reported."
    seconds = int((_utc(deadline) - now).total_seconds())
    if seconds <= 0:
        return None
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes}m {seconds}s left (until {_utc(deadline):%Y-%m-%d %H:%M:%S} UTC)."


def _key(*parts):
    return hashlib.sha256(repr(parts).encode()).hexdigest()


def _broker_pending(approvals, now):
    age = timedelta(minutes=OversightConfig.from_env().max_approval_age_minutes)
    for item in approvals:
        if item.state != "pending":
            continue
        limits = [_utc(item.expires_at)] if item.expires_at else []
        if item.created_at:
            limits.append(_utc(item.created_at) + age)
        remaining = _deadline(min(limits, default=None), now)
        if remaining:
            yield (
                _key(item.approval_id),
                f"Order approval waiting in the broker app. {remaining}",
            )


def _local_pending(workflow, now):
    store = workflow.store
    policy = workflow.execution_policy
    minutes = policy.config.max_review_age_minutes
    for order in store.list_proposals(
        status=ProposalStatus.BROKER_REVIEWED.value, limit=None
    ):
        if not policy.evaluate(order, approved_by="operator").approved:
            continue
        expires = None
        if minutes > 0 and order.broker_reviewed_at:
            expires = _utc(order.broker_reviewed_at) + timedelta(minutes=minutes)
        remaining = _deadline(expires, now)
        if remaining:
            yield (
                _key(order.id, order.broker_reviewed_at),
                f"Order approval waiting on the dashboard. {remaining}",
            )
    for change in store.list_parameter_changes(status="proposed", limit=None):
        yield (
            _key("parameter", change.id),
            "Parameter change awaiting review on the dashboard. No expiry.",
        )
    for tier in store.list_credit_tiers():
        if tier.pending_tier:
            yield (
                _key("tier", tier.key, tier.requested_at),
                "Credit tier increase awaiting approval on the dashboard. No expiry.",
            )


def _daily(report):
    positions = int(report.account_summary.get("position_count", 0))
    fills = int(report.trade_summary.get("filled_order_count", 0))
    failed = int(report.risk_summary.get("failed_task_count", 0))
    return (
        f"Daily review {report.report_date.isoformat()}: {positions} open positions, "
        f"{fills} filled orders, {failed} failed tasks, {len(report.anomalies)} anomalies."
    )


def _transition(state, halted, lines):
    if state.halted != halted:
        lines.append("Trading halted." if halted else "Trading halt cleared.")
        state.halted = halted


def _safety_lines(state, event, lines):
    payload = event["payload"]
    errors = payload["error_count"]
    if type(errors) is not int or errors < 0:
        raise ValueError("invalid error count")
    fingerprint = _key(errors, payload.get("error_codes")) if errors else None
    if errors and fingerprint != state.safety_fingerprint:
        lines.append(f"Live safety check failed. Errors: {errors}.")
    state.safety_fingerprint = fingerprint
    state.safety_checked_at = datetime.fromisoformat(event["created_at"])


def _automatic_lines(kind, payload, lines):
    if kind == "automation_demoted":
        from .automation import BREAKERS

        codes = sorted(BREAKERS.intersection(payload["breakers"]))
        lines.append("Automation lowered to propose. Breakers: " + ", ".join(codes))
    elif kind == "retrospective_generated":
        lines.append(
            f"Weekly review: {int(payload['cases'])} cases, {int(payload['mined'])} golden candidates. See Automation."
        )
    elif kind == "automatic_order_held":
        from ..trading.automatic import REASONS

        if payload.get("reason") in REASONS:
            lines.append(
                f"Paper submission held ({payload['reason']}). Review the proposal on the dashboard."
            )


def _event_lines(store, state, event, lines):
    kind, payload = event["event_type"], event["payload"]
    if not isinstance(payload, dict):
        raise ValueError("invalid payload")
    if kind in {
        "automation_demoted",
        "automatic_order_held",
        "retrospective_generated",
    }:
        _automatic_lines(kind, payload, lines)
    elif kind == "trading_halted":
        _transition(state, True, lines)
    elif kind == "trading_resumed":
        if payload.get("halted"):
            lines.append("One halt cleared. Trading remains halted.")
        _transition(state, bool(payload.get("halted")), lines)
    elif kind == "live_safety_checked":
        _safety_lines(state, event, lines)
    elif kind == "daily_review_generated":
        if not isinstance(payload["report_id"], str):
            raise ValueError("invalid report id")
        report = store.get_daily_report(payload["report_id"])
        if report:
            lines.append(_daily(report))


def _events(store, state, now):
    lines = []
    cutoff = now - timedelta(days=1)
    if not state.safety_checked_at or state.safety_checked_at < cutoff:
        state.safety_fingerprint = None
    for event in store.audit_since(state.cursor, cutoff):
        try:
            _event_lines(store, state, event, lines)
        except (KeyError, ValueError, TypeError, OverflowError):
            logger.warning("Skipped malformed notification audit event")
        state.cursor = event["id"]
    # Include sentinel changes made by hand without an audit event.
    _transition(state, HaltGuard(store).status()["halted"], lines)
    return lines


class Notifications:
    def __init__(self, workflow, channel: Channel, dashboard: str):
        self.workflow = workflow
        self.channel = channel
        self.dashboard = dashboard_origin(dashboard)
        self.stopped = Event()
        self.threads: list[Thread] = []

    @classmethod
    def from_env(cls, workflow):
        mode = os.getenv("TRADING_PLATFORM_NOTIFICATIONS", "").strip().lower()
        if mode in {"", "off"}:
            return None
        if mode != "email":
            raise ValueError("Unsupported notification channel")
        return cls(
            workflow, EmailChannel(), os.environ["TRADING_PLATFORM_DASHBOARD_URL"]
        )

    def poll(self):
        self._local_poll()
        self._broker_poll()

    def _local_poll(self):
        store = self.workflow.store
        previous = store.notification_state()
        state = previous.model_copy(deep=True)
        lines = _events(store, state, utc_now())
        local = dict(_local_pending(self.workflow, utc_now()))
        lines.extend(msg for key, msg in local.items() if key not in state.approvals)
        state.approvals = set(local)
        # Local alerts should not have to wait for the broker API.
        self._deliver(lines)
        if state != previous:
            store.save_notification_state(state)

    def _broker_poll(self):
        store = self.workflow.store
        try:
            approvals = asyncio.run(self.workflow.broker.list_trade_approvals())
            broker = dict(_broker_pending(approvals, utc_now()))
        except Exception:
            # Never log transport exceptions, raw broker replies or credentials.
            logger.warning("Notification broker approval check failed")
            return
        if self.stopped.is_set():
            return
        state = store.notification_state("broker").model_copy(deep=True)
        if state.approvals == set(broker):
            return
        self._deliver(
            [msg for key, msg in broker.items() if key not in state.approvals]
        )
        state.approvals = set(broker)
        store.save_notification_state(state, "broker")

    def _deliver(self, lines):
        if lines:
            lines.extend(
                [
                    "",
                    f"Dashboard: {self.dashboard}",
                    "Use the dashboard or broker app. Replies are not monitored.",
                ]
            )
            self.channel.send("\n".join(lines))

    def start(self):
        if any(thread.is_alive() for thread in self.threads):
            logger.warning(
                "Notification threads still running. Skipping duplicate start."
            )
            return
        self.stopped.clear()
        self.threads = [
            Thread(target=self._run, args=(poll,), name=name, daemon=True)
            for name, poll in (
                ("operator-notifications", self._local_poll),
                ("broker-notifications", self._broker_poll),
            )
        ]
        for thread in self.threads:
            thread.start()

    def stop(self):
        self.stopped.set()
        for thread in self.threads:
            thread.join(timeout=1)

    def _run(self, poll):
        while not self.stopped.is_set():
            try:
                poll()
            except Exception:
                logger.warning("Notification delivery failed. Will retry.")
            self.stopped.wait(POLL_SECONDS)
