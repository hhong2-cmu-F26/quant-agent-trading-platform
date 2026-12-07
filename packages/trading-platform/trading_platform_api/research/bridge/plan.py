"""Turn a research decision into a bounded order proposal, deterministically.

This is where an LLM's opinion meets money, so nothing here trusts model text
for size. The rating picks a direction and a fraction of a configured notional;
quantity, limit price and the protection plan are computed from the reference
price, the synced position and buying power. The result is only a proposal: it
still has to pass risk, protection, broker and execution-policy review.

| Rating      | Holding? | Result                              |
|-------------|----------|-------------------------------------|
| Buy         | any      | BUY, full target notional           |
| Overweight  | any      | BUY, overweight fraction of target  |
| Hold        | any      | nothing                             |
| Underweight | yes      | SELL, underweight fraction of shares|
| Sell        | yes      | SELL, the whole position            |
| Underweight/Sell | no  | nothing (long-only)                 |
| REVIEW / missing | any | nothing                             |
"""

from __future__ import annotations

import math
from typing import Any
from dataclasses import dataclass, field
from enum import Enum

from ...core.models import (
    OrderProposalCreate,
    OrderSide,
    OrderType,
    ProtectionPlan,
    ResearchRun,
    ResearchRunStatus,
)

STRATEGY_ID = "llm_multi_agent_v1"


class BridgeAction(str, Enum):
    BUY = "buy"
    SELL = "sell"
    NONE = "none"


@dataclass(frozen=True)
class BridgeConfig:
    strategy_id: str = STRATEGY_ID
    target_notional: float = 1_000.0
    overweight_fraction: float = 0.5
    underweight_fraction: float = 0.5
    limit_price_buffer_pct: float = (
        0.2  # percent above (buy) / below (sell) the reference price
    )
    max_entry_deviation_pct: float = (
        3.0  # trader entry used only within this distance of the reference
    )
    default_max_loss_pct: float = (
        5.0  # stop used when the trader's is missing or unusable
    )
    max_stop_distance_pct: float = (
        10.0  # a trader stop further than this below entry is not used
    )


@dataclass
class BridgePlan:
    action: BridgeAction
    reason: str
    rating: str | None = None
    request: OrderProposalCreate | None = None
    notes: list[str] = field(default_factory=list)


def decision_rating(run: ResearchRun) -> str | None:
    decision = run.portfolio_decision or {}
    return decision.get("rating") or run.rating


def plan_order(
    run: ResearchRun,
    *,
    agent_id: str,
    reference_price: float | None,
    position_quantity: float = 0.0,
    buying_power: float | None = None,
    config: BridgeConfig | None = None,
    sizing: dict[str, Any] | None = None,
) -> BridgePlan:
    """``sizing`` (research/credit/tiers.py) is the Portfolio Manager key's credit
    tier and multiplier when credit_mode is size; None leaves sizing alone."""
    config = config or BridgeConfig()
    rating = decision_rating(run)
    if run.status != ResearchRunStatus.COMPLETED:
        return BridgePlan(
            BridgeAction.NONE, f"research run is {run.status.value}", rating
        )
    if rating not in {"Buy", "Overweight", "Hold", "Underweight", "Sell"}:
        return BridgePlan(
            BridgeAction.NONE, "decision has no readable rating (REVIEW)", rating
        )
    if rating == "Hold":
        return BridgePlan(BridgeAction.NONE, "rating is Hold", rating)
    if sizing and sizing["tier"] == "probation" and rating in ("Buy", "Overweight"):
        # Sells lower risk, so they still go through.
        return BridgePlan(
            BridgeAction.NONE,
            f"credit tier probation: shadow only, no buy ({sizing['key']})",
            rating,
        )
    gate = run.evidence_gate
    if gate is not None and not gate.get("passed", False):
        reasons = (
            "; ".join(gate.get("reasons") or []) or "claims not supported by evidence"
        )
        return BridgePlan(
            BridgeAction.NONE,
            f"evidence gate held the decision (REVIEW): {reasons}"[:600],
            rating,
        )
    if (
        reference_price is None
        or not math.isfinite(reference_price)
        or reference_price <= 0
    ):
        return BridgePlan(BridgeAction.NONE, "no usable reference price", rating)

    if rating in ("Buy", "Overweight"):
        plan = _plan_buy(
            run, rating, agent_id, reference_price, buying_power, config, sizing
        )
    else:
        plan = _plan_sell(
            run, rating, agent_id, reference_price, position_quantity, config
        )
    if sizing and plan.request is not None:
        plan.request.credit_tier = sizing["tier"]
    return plan


def _rationale(run: ResearchRun, rating: str, notes: list[str]) -> str:
    summary = ((run.portfolio_decision or {}).get("executive_summary") or "").strip()
    text = f"[research_run {run.id}] {rating}: {summary}"[:900]
    return text + (f" | bridge: {'; '.join(notes)}" if notes else "")


def _plan_buy(
    run, rating, agent_id, reference, buying_power, config, sizing=None
) -> BridgePlan:
    notes: list[str] = []
    notional = config.target_notional * (
        1.0 if rating == "Buy" else config.overweight_fraction
    )
    if sizing:
        notional *= sizing["multiplier"]
        notes.append(
            f"credit tier {sizing['tier']}: notional x{sizing['multiplier']:g}"
        )
    if buying_power is not None and buying_power < notional:
        notes.append(f"notional capped by buying power {buying_power:.2f}")
        notional = max(0.0, buying_power)

    limit = round(reference * (1 + config.limit_price_buffer_pct / 100), 2)
    entry = (run.trader_proposal or {}).get("entry_price")
    if isinstance(entry, (int, float)) and entry > 0:
        deviation = abs(entry - reference) / reference * 100
        if deviation <= config.max_entry_deviation_pct:
            limit = round(min(limit, entry), 2)
            notes.append(f"trader entry {entry:.2f} used")
        else:
            notes.append(
                f"trader entry {entry:.2f} ignored ({deviation:.1f}% from reference)"
            )

    quantity = math.floor(notional / limit) if limit > 0 else 0
    if quantity < 1:
        return BridgePlan(
            BridgeAction.NONE,
            "target notional buys less than one share",
            rating,
            notes=notes,
        )

    stop = (run.trader_proposal or {}).get("stop_loss")
    plan = ProtectionPlan(required=True, notes="from research bridge")
    if (
        isinstance(stop, (int, float))
        and 0 < stop < limit
        and (limit - stop) / limit * 100 <= config.max_stop_distance_pct
    ):
        plan.stop_loss_price = round(float(stop), 2)
        notes.append(f"trader stop {stop:.2f} used")
    else:
        plan.max_loss_pct = config.default_max_loss_pct
        if stop is not None:
            notes.append(
                f"trader stop {stop} unusable; default max loss {config.default_max_loss_pct}%"
            )
    target = (run.portfolio_decision or {}).get("price_target")
    if isinstance(target, (int, float)) and target > limit:
        plan.take_profit_price = round(float(target), 2)

    request = OrderProposalCreate(
        agent_id=agent_id,
        symbol=run.symbol,
        side=OrderSide.BUY,
        quantity=float(quantity),
        order_type=OrderType.LIMIT,
        limit_price=limit,
        strategy_id=config.strategy_id,
        protection_plan=plan,
        rationale=_rationale(run, rating, notes),
    )
    return BridgePlan(
        BridgeAction.BUY,
        f"{rating}: buy {quantity} at {limit:.2f}",
        rating,
        request,
        notes,
    )


def _plan_sell(
    run, rating, agent_id, reference, position_quantity, config
) -> BridgePlan:
    if position_quantity <= 0:
        return BridgePlan(
            BridgeAction.NONE, f"{rating} with no position (long-only)", rating
        )
    quantity = (
        position_quantity
        if rating == "Sell"
        else math.floor(position_quantity * config.underweight_fraction)
    )
    if quantity <= 0:
        return BridgePlan(BridgeAction.NONE, "position too small to trim", rating)
    limit = round(reference * (1 - config.limit_price_buffer_pct / 100), 2)
    request = OrderProposalCreate(
        agent_id=agent_id,
        symbol=run.symbol,
        side=OrderSide.SELL,
        quantity=float(quantity),
        order_type=OrderType.LIMIT,
        limit_price=limit,
        strategy_id=config.strategy_id,
        rationale=_rationale(run, rating, []),
    )
    return BridgePlan(
        BridgeAction.SELL, f"{rating}: sell {quantity} at {limit:.2f}", rating, request
    )
