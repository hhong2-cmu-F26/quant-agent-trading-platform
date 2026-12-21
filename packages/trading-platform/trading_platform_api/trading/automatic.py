"""S.3 paper execution. Only the research bridge can supply a PM identity."""

from datetime import time
from decimal import Decimal
from dataclasses import replace
from math import isfinite

from ..core.models import OrderSide, OrderType, ProposalStatus, utc_now
from ..data.market_calendar import close_hour, is_trading_day
from ..ops import automation
from ..research.credit.ledger import CreditConfig
from ..research.parameters import active_research_parameters
from ..research.credit.tiers import SIZE_MODE, sizing_for
from .mandate import MandateRefusal, NY

REASONS = frozenset(
    {
        "approval_changed",
        "permission",
        "session",
        "credit",
        "reviews",
        "protection",
        "limits",
        "daily_limit",
        "breaker",
        "mandate",
        "dispatch",
        "preflight",
    }
)


def _require(ok, code):
    if not ok:
        raise MandateRefusal(code)


def _permission(wf, order):
    state = automation.current(wf.store)
    entry = wf.store.paper_permission()
    from ..strategies.registry import registry, LLM

    _require(registry(wf.store).entries[LLM].mode == "paper", "permission")
    _require(
        wf.broker.broker_name == "paper"
        and state.level == "auto"
        and entry.strategy_id == order.strategy_id
        and entry.mode == "paper"
        and entry.auto_approve
        and entry.approved_by
        and order.created_at >= max(state.changed_at, entry.changed_at),
        "permission",
    )
    _require(not automation.active(wf), "breaker")
    return entry


def _credit(wf, order, day):
    run = (
        wf.store.get_research_run(order.research_run_id)
        if order.research_run_id
        else None
    )
    _require(
        run
        and run.proposal_id == order.id
        and run.agent_id == order.agent_id
        and run.symbol == order.symbol
        and run.broker_mode == "paper"
        and run.trade_date == day.isoformat()
        and run.status == "completed"
        and (run.evidence_gate or {}).get("passed") is True,
        "reviews",
    )
    # Apply computed demotions even when credit sizing is in observation mode.
    params, _ = active_research_parameters(wf.store)
    config = replace(CreditConfig.from_params(params), mode=SIZE_MODE)
    credit = sizing_for(wf.store, run, config)
    _require(
        credit
        and credit["tier"] in {"standard", "trusted"}
        and order.credit_tier in {None, "standard", "trusted"},
        "credit",
    )
    return credit


def _reviews(wf, order, now):
    policy = wf.execution_policy
    age = policy.config.max_review_age_minutes
    # Creation bounds the age of all four reviews, including untimestamped ones.
    _require(
        isfinite(age)
        and age > 0
        and 0 <= (now - order.created_at).total_seconds() <= age * 60
        and order.broker_reviewed_at
        and order.created_at <= order.broker_reviewed_at <= now,
        "reviews",
    )
    decision = policy.evaluate(order, approved_by="automation")
    _require(decision.approved and wf.risk.review(order).approved, "reviews")
    if order.side == OrderSide.BUY:
        _require(
            wf.protective.config.enabled
            and wf.broker.supports_protective_orders
            and order.quantity.is_integer()
            and wf.protective.exit_prices(
                order, order.quantity, order.limit_price, order.limit_price
            ).ok,
            "protection",
        )
    return decision


def _amount(wf, order):
    wf.mandate.check_current()
    limits = wf.mandate.policy
    cap = wf.execution_policy.config.max_reviewed_notional
    single, daily = limits.max_auto_order_notional, limits.max_auto_daily_notional
    _require(single and daily and isfinite(cap) and max(single, daily) <= cap, "limits")
    _require(
        order.order_type == OrderType.LIMIT
        and order.limit_price
        and order.limit_price > 0
        and order.quantity > 0,
        "limits",
    )
    amount = Decimal(str(order.quantity)) * Decimal(str(order.limit_price))
    _require(
        amount.is_finite() and amount <= Decimal(str(min(single, daily))), "limits"
    )
    return float(amount)


def _check(wf, order, now):
    entry = _permission(wf, order)
    amount = _amount(wf, order)
    credit = _credit(wf, order, now.astimezone(NY).date())
    decision = _reviews(wf, order, now)
    decision.checks.update(
        paper_automatic=True,
        credit_key=credit["key"],
        credit_tier=credit["tier"],
        auto_notional=amount,
        registry_approved_by=entry.approved_by,
        priority=entry.priority,
    )
    return decision


def _hold(store, order, reason):
    code = reason if reason in REASONS else "mandate"
    store.audit("automatic_order_held", proposal_id=order.id, reason=code)
    return code


def approve(wf, order):
    """Promote only a freshly reviewed cycle proposal awaiting a human."""
    if wf.broker.broker_name != "paper" or automation.current(wf.store).level != "auto":
        return False
    try:
        with wf.mandate.reservation_lock():
            _require(
                order.status == ProposalStatus.BROKER_REVIEWED
                and wf.store.get_proposal(order.id) == order
                and not order.execution
                and not order.dispatch_reserved_at,
                "reviews",
            )
            decision = _check(wf, order, utc_now())
            wf.store.audit(
                "order_approved_for_execution",
                proposal_id=order.id,
                approval="automatic",
                approved_by="automation",
                checks=decision.checks,
            )
            wf.store.save_proposal(
                order.model_copy(
                    update={
                        "execution_policy": decision,
                        "status": ProposalStatus.APPROVED_FOR_EXECUTION,
                        "updated_at": utc_now(),
                    }
                )
            )
        return True
    except MandateRefusal as exc:
        _hold(wf.store, order, str(exc))
        return False


def _in_session(now):
    local = now.astimezone(NY)
    return is_trading_day(local.date()) and time(9, 35) <= local.time() < time(
        close_hour(local.date())
    )


def recheck(guard, order):
    now = utc_now()
    _require(_in_session(now), "session")
    return _check(guard.workflow, order, now).checks["auto_notional"]


def reserve(guard, order, now):
    """Called inside the same cross-process lock as mandate capacity reservation."""
    amount = recheck(guard, order)
    day = now.astimezone(NY).date()
    used = sum(
        Decimal(str(p.automatic_notional))
        for p in guard.store.list_proposals(limit=None)
        if p.automatic_notional is not None
        and p.dispatch_reserved_at
        and p.dispatch_reserved_at.astimezone(NY).date() == day
    )
    _require(
        used + Decimal(str(amount))
        <= Decimal(str(guard.policy.max_auto_daily_notional)),
        "daily_limit",
    )
    return amount


def _priority(order):
    return (
        order.side != OrderSide.SELL,
        -order.execution_policy.checks["priority"],
        order.created_at,
        order.id,
    )


async def _refresh(wf, order):
    _require(
        await automation.sample(wf) and automation.current(wf.store).level == "auto",
        "breaker",
    )
    _require(_in_session(utc_now()), "session")
    wf.broker.capabilities.require(order.instrument)
    review = await wf.broker.review_equity_order(order)
    _require(review.approved and not review.warnings, "reviews")


def _preflight_only(store, order):
    # Broker submission always has a durable reservation. A failed protective
    # cancellation also needs attention, even if no sell was sent.
    saved = store.get_proposal(order.id)
    return (
        saved
        and not saved.dispatch_reserved_at
        and not saved.execution
        and saved.status != ProposalStatus.FAILED
    )


async def submit_approved(wf):
    result = {"submitted": [], "held": {}}
    if wf.broker.broker_name != "paper" or automation.current(wf.store).level != "auto":
        return result
    orders = wf.store.list_proposals(
        status=ProposalStatus.APPROVED_FOR_EXECUTION.value, limit=None
    )
    eligible = [
        p
        for p in orders
        if p.execution_policy
        and p.execution_policy.checks.get("paper_automatic")
        and not p.dispatch_reserved_at
    ]
    for order in sorted(eligible, key=_priority):
        try:
            await _refresh(wf, order)
            await wf.submit(order.id, automatic=order)
            result["submitted"].append(order.id)
        except MandateRefusal as exc:
            result["held"][order.id] = _hold(wf.store, order, str(exc))
        except Exception:  # noqa: BLE001 - never retry an uncertain dispatch in this batch
            if _preflight_only(wf.store, order):
                result["held"][order.id] = _hold(wf.store, order, "preflight")
                continue
            result["held"][order.id] = _hold(wf.store, order, "dispatch")
            automation.trip(wf.store, "dispatch")
            break
    return result
