"""Heartbeat and restart recovery for the single task worker per database."""

from __future__ import annotations

import logging
import os
import time
from uuid import uuid4

from ..core.models import ProposalStatus, WorkerHeartbeat, utc_now
from ..core.store import Repository

logger = logging.getLogger(__name__)
RETRY_SECONDS = 30


def _stale(beat, now):
    age = (now - beat.heartbeat_at).total_seconds()
    return age < 0 or age >= beat.stale_after_seconds


def worker_status(store: Repository) -> dict:
    beat = store.get_worker_heartbeat()
    if beat is None:
        required = _needs_recovery(store)
        return {
            "state": "never_seen",
            "cycles_blocked": required,
            "reconciliation_required": required,
            "heartbeat_at": None,
        }
    now = utc_now()
    age = (now - beat.heartbeat_at).total_seconds()
    state = "recovering" if beat.reconciliation_required else "healthy"
    if _stale(beat, now):
        state = "stale"
    return {
        **beat.model_dump(mode="json"),
        "age_seconds": int(age),
        "state": state,
        "reconciliation_required": state != "healthy",
        "cycles_blocked": state != "healthy",
    }


def _needs_recovery(store):
    return any(
        order.status == ProposalStatus.SUBMITTED
        or (order.dispatch_reserved_at and not order.execution)
        or order.protective_order
        for order in store.list_proposals(limit=None)
    )


class WorkerLiveness:
    def __init__(self, store: Repository):
        self.store = store
        self.instance_id = uuid4().hex
        self.timeout = int(os.getenv("TRADING_PLATFORM_WORKER_STALE_SECONDS", "300"))
        if self.timeout <= 0:
            raise ValueError("TRADING_PLATFORM_WORKER_STALE_SECONDS must be positive")
        self.next_attempt = 0.0

    def poll(self, reconcile):
        previous = self.store.get_worker_heartbeat()
        starting = previous is None or previous.instance_id != self.instance_id
        if starting:
            beat = WorkerHeartbeat(
                instance_id=self.instance_id,
                heartbeat_at=utc_now(),
                stale_after_seconds=self.timeout,
                reconciliation_required=previous is not None
                or _needs_recovery(self.store),
                last_reconciled_at=previous.last_reconciled_at if previous else None,
            )
        else:
            beat = previous.model_copy(update={"heartbeat_at": utc_now()})
            if _stale(previous, beat.heartbeat_at):
                beat.reconciliation_required = True
        # Persist the gate before any broker I/O. A second crash cannot clear it.
        self.store.save_worker_heartbeat(beat)
        if starting:
            self.store.audit(
                "worker_started",
                instance_id=self.instance_id,
                reconciliation_required=beat.reconciliation_required,
            )
        if beat.reconciliation_required and time.monotonic() >= self.next_attempt:
            from .automation import restart

            restart(self.store, beat.heartbeat_at)
            self._recover(beat, reconcile)

    def _recover(self, beat, reconcile):
        try:
            if reconcile is None:
                raise RuntimeError("no order reconciliation service")
            report = reconcile()
            if report["skipped"]:
                raise ValueError("submitted order missing execution receipt")
            if any(
                p.dispatch_reserved_at and not p.execution
                for p in self.store.list_proposals(limit=None)
            ):
                raise ValueError("unresolved order dispatch")
        except Exception as exc:
            self.next_attempt = time.monotonic() + RETRY_SECONDS
            beat.recovery_error = type(exc).__name__
            logger.exception("Restart reconciliation incomplete, cycles remain queued")
            self.store.audit(
                "worker_reconciliation_failed",
                instance_id=self.instance_id,
                error=beat.recovery_error,
            )
        else:
            beat.recovery_error = None
            beat.reconciliation_required = False
            beat.last_reconciled_at = utc_now()
            self.store.audit(
                "worker_reconciled",
                instance_id=self.instance_id,
                checked=report["checked"],
            )
        beat.heartbeat_at = utc_now()
        self.store.save_worker_heartbeat(beat)
