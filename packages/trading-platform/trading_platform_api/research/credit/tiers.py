"""Sizing and probation (Phase M.4, docs/agent-credit.md).

With ``credit_mode`` at ``size``, the tier of a run's Portfolio Manager key sizes
the trade the bridge plans:

* trusted: ``credit_trusted_multiplier`` times the target notional (1.0 unless an
  approved change raises it)
* standard: the target notional
* watch: ``watch_multiplier`` times it, and the proposal needs a person's approval
* probation: shadow only for buys. The bridge makes no buy proposal; the run still
  settles and keeps earning credit. Sells still go through, since they lower risk.

The tier in force is stored per key. The settle task compares it with the tier the
record now gives: a move to less risk is applied at once and audited; a move to
more risk waits as a pending tier until a person approves it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import numpy as np
from threading import RLock
from ...data.files import locked

from ...core.models import CreditTierState, ResearchRun, utc_now
from ...core.store import Repository
from .ledger import (
    PORTFOLIO_MANAGER,
    TIERS,
    CreditConfig,
    leaderboard,
    record,
    role_key,
)

SIZE_MODE = "size"
# Trading days of credit history needed before sizing may be turned on.
MIN_HISTORY_DAYS = 40


def risk_rank(tier: str) -> int:
    """Where ``tier`` sits from least risk (probation) to most (trusted)."""
    return TIERS.index(tier) if tier in TIERS else TIERS.index("standard")


def multiplier(tier: str, config: CreditConfig) -> float:
    return {
        "probation": 0.0,
        "watch": config.watch_multiplier,
        "standard": 1.0,
        "trusted": config.trusted_multiplier,
    }.get(tier, 1.0)


def tier_in_force(store: Repository, key: str) -> str:
    state = store.get_credit_tier(key)
    return state.tier if state else "standard"


def sizing_for(
    store: Repository, run: ResearchRun, config: CreditConfig
) -> dict[str, Any] | None:
    """How the run's Portfolio Manager key sizes its trade, or None when sizing is off.

    The tier is the one in force, or the one the record gives now when that carries
    less risk: a fall applies before the next settle task stores it. A rise still
    waits for a person.
    """
    if config.mode != SIZE_MODE:
        return None
    key = role_key(run, PORTFOLIO_MANAGER)
    entries = [
        e
        for e in store.list_credit_entries()
        if e.key == key and e.scope in ("live", "paper")
    ]
    now = record(key, entries, None, config).tier
    tier = min(tier_in_force(store, key), now, key=risk_rank)
    return {"key": key, "tier": tier, "multiplier": multiplier(tier, config)}


_TIER_LOCK = RLock()


def _lock(store):
    path = getattr(store, "path", None)
    return locked(f"{path}.tiers") if path else _TIER_LOCK


def sync_tiers(store: Repository, config: CreditConfig, as_of: str | None = None):
    with _lock(store):
        return _sync_tiers(store, config, as_of)


def _sync_tiers(
    store: Repository, config: CreditConfig, as_of: str | None = None
) -> dict[str, list[str]]:
    """Bring each Portfolio Manager key's tier in line with its record.

    Returns the keys lowered (applied), raised to pending (awaiting approval), and
    cleared (a pending raise the record no longer supports).
    """
    changed: dict[str, list[str]] = {"lowered": [], "requested": [], "cleared": []}
    seen = set()
    for row in leaderboard(store, "decisions", as_of, config):
        if row["role"] != PORTFOLIO_MANAGER:
            continue
        key, computed = row["key"], row["tier"]
        seen.add(key)
        state = store.get_credit_tier(key) or CreditTierState(key=key)
        state.computed_tier = computed
        state.evidence = {
            k: row.get(k) for k in ("reliability", "interval", "tier", "weighted_count")
        }
        if risk_rank(computed) < risk_rank(state.tier):
            outcome = _lower(store, state, row)
        elif risk_rank(computed) > risk_rank(state.tier):
            outcome = _request_raise(store, state, row)
        else:
            outcome = _hold(store, state)
        if outcome:
            changed[outcome].append(key)
    for stale in store.list_credit_tiers():
        if stale.pending_tier and stale.key not in seen:
            _hold(store, stale)
            changed["cleared"].append(stale.key)
    return changed


def _lower(store: Repository, state: CreditTierState, row: dict) -> str:
    """A worse record lowers the tier at once."""
    previous, computed = state.tier, row["tier"]
    state.tier, state.pending_tier, state.requested_at = computed, None, None
    state.approved_by, state.updated_at = None, utc_now()
    store.save_credit_tier(state)
    store.audit(
        "credit_tier_lowered",
        key=state.key,
        from_tier=previous,
        to_tier=computed,
        reliability=row["reliability"],
        interval=row["interval"],
    )
    return "lowered"


def _request_raise(store: Repository, state: CreditTierState, row: dict) -> str | None:
    """A better record asks for a raise, which waits for approval."""
    computed = row["tier"]
    if state.pending_tier == computed:
        store.save_credit_tier(state)
        return None
    now = utc_now()
    state.pending_tier, state.requested_at = computed, now
    state.updated_at = now
    store.save_credit_tier(state)
    store.audit(
        "credit_tier_raise_requested",
        key=state.key,
        from_tier=state.tier,
        to_tier=computed,
        reliability=row["reliability"],
        interval=row["interval"],
    )
    return "requested"


def _hold(store: Repository, state: CreditTierState) -> str | None:
    """An unchanged record withdraws any raise it no longer supports."""
    outcome = None
    if state.pending_tier is not None:
        store.audit(
            "credit_tier_raise_withdrawn",
            key=state.key,
            tier=state.tier,
            withdrawn=state.pending_tier,
        )
        outcome = "cleared"
    state.pending_tier, state.requested_at = None, None
    state.updated_at = utc_now()
    store.save_credit_tier(state)
    return outcome


def approve_raise(
    store: Repository, key: str, approved_by: str, *, expected=None
) -> CreditTierState:
    from ..parameters import active_research_parameters

    with _lock(store):
        if expected is not None:
            before = store.get_credit_tier(key)
            if not before or before.pending_tier != expected:
                raise ValueError("pending tier changed, review the latest evidence")
            requested = expected
            config = CreditConfig.from_params(active_research_parameters(store)[0])
            _sync_tiers(store, config)
            after = store.get_credit_tier(key)
            if not requested or not after or requested != after.pending_tier:
                raise ValueError("pending tier changed, review the latest evidence")
        return _approve_raise(store, key, approved_by)


def _approve_raise(store: Repository, key: str, approved_by: str) -> CreditTierState:
    """Put a key's pending raise in force. Needs a named person."""
    approved_by = (approved_by or "").strip()
    if not approved_by:
        raise ValueError("approved_by is required to raise a credit tier")
    state = store.get_credit_tier(key)
    if state is None or state.pending_tier is None:
        raise ValueError("this key has no pending tier raise")
    previous, state.tier = state.tier, state.pending_tier
    state.pending_tier, state.requested_at = None, None
    state.approved_by, state.updated_at = approved_by, utc_now()
    store.save_credit_tier(state)
    store.audit(
        "credit_tier_raised",
        key=key,
        from_tier=previous,
        to_tier=state.tier,
        approved_by=approved_by,
    )
    return state


def history_days(store: Repository, today: str | None = None) -> int:
    """Trading days since the first live or paper credit entry was posted."""
    posted = [
        e.created_at for e in store.list_credit_entries() if e.scope != "backtest"
    ]
    if not posted:
        return 0
    first = min(posted)
    if first.tzinfo is None:
        first = first.replace(tzinfo=UTC)
    today = today or datetime.now(UTC).date().isoformat()
    start = first.date().isoformat()
    return int(np.busday_count(start, today)) if start < today else 0
