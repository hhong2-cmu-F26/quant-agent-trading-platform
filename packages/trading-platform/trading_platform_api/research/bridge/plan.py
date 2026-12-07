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


@dataclass(frozen=True)
class OrderContext:
    """Who proposes and what the account holds: the reference price, the position
    already held and the buying power (None: unknown)."""

    agent_id: str
    reference_price: float | None
    position_quantity: float = 0.0
    buying_power: float | None = None


def plan_order(
    run: ResearchRun,
    context: OrderContext,
    config: BridgeConfig | None = None,
    sizing: dict[str, Any] | None = None,
) -> BridgePlan:
    """``sizing`` (research/credit/tiers.py) is the Portfolio Manager key's credit
    tier and multiplier when credit_mode is size; None leaves sizing alone."""
    config = config or BridgeConfig()
    rating = decision_rating(run)
    reason = _held(run, rating, sizing, context.reference_price)
    if reason is not None:
        return BridgePlan(BridgeAction.NONE, reason, rating)
    planner = _Planner(run, rating, context, config, sizing)
    plan = planner.buy() if rating in ("Buy", "Overweight") else planner.sell()
    if sizing and plan.request is not None:
        plan.request.credit_tier = sizing["tier"]
    return plan


def _held(
    run: ResearchRun,
    rating: str | None,
    sizing: dict[str, Any] | None,
    reference_price: float | None,
) -> str | None:
    """Why the decision makes no order, or None when it may."""
    if run.status != ResearchRunStatus.COMPLETED:
        return f"research run is {run.status.value}"
    if rating not in {"Buy", "Overweight", "Hold", "Underweight", "Sell"}:
        return "decision has no readable rating (REVIEW)"
    if rating == "Hold":
        return "rating is Hold"
    if sizing and sizing["tier"] == "probation" and rating in ("Buy", "Overweight"):
        # Sells lower risk, so they still go through.
        return f"credit tier probation: shadow only, no buy ({sizing['key']})"
    return _unsupported(run, reference_price)


def _unsupported(run: ResearchRun, reference_price: float | None) -> str | None:
    """Why the decision's evidence or price can't carry an order, or None."""
    gate = run.evidence_gate
    if gate is not None and not gate.get("passed", False):
        reasons = (
            "; ".join(gate.get("reasons") or []) or "claims not supported by evidence"
        )
        return f"evidence gate held the decision (REVIEW): {reasons}"[:600]
    if (
        reference_price is None
        or not math.isfinite(reference_price)
        or reference_price <= 0
    ):
        return "no usable reference price"
    return None


def _rationale(run: ResearchRun, rating: str, notes: list[str]) -> str:
    summary = ((run.portfolio_decision or {}).get("executive_summary") or "").strip()
    text = f"[research_run {run.id}] {rating}: {summary}"[:900]
    return text + (f" | bridge: {'; '.join(notes)}" if notes else "")


@dataclass
class _Planner:
    """Turns one actionable rating into an order request."""

    run: ResearchRun
    rating: str
    context: OrderContext
    config: BridgeConfig
    sizing: dict[str, Any] | None = None

    def buy(self) -> BridgePlan:
        config, rating = self.config, self.rating
        notes: list[str] = []
        notional = config.target_notional * (
            1.0 if rating == "Buy" else config.overweight_fraction
        )
        if self.sizing:
            notional *= self.sizing["multiplier"]
            notes.append(
                f"credit tier {self.sizing['tier']}: notional x{self.sizing['multiplier']:g}"
            )
        buying_power = self.context.buying_power
        if buying_power is not None and buying_power < notional:
            notes.append(f"notional capped by buying power {buying_power:.2f}")
            notional = max(0.0, buying_power)
        limit = self._buy_limit(notes)
        quantity = math.floor(notional / limit) if limit > 0 else 0
        if quantity < 1:
            return BridgePlan(
                BridgeAction.NONE,
                "target notional buys less than one share",
                rating,
                notes=notes,
            )
        request = OrderProposalCreate(
            agent_id=self.context.agent_id,
            symbol=self.run.symbol,
            side=OrderSide.BUY,
            quantity=float(quantity),
            order_type=OrderType.LIMIT,
            limit_price=limit,
            strategy_id=config.strategy_id,
            protection_plan=self._protection(limit, notes),
            rationale=_rationale(self.run, rating, notes),
        )
        return BridgePlan(
            BridgeAction.BUY,
            f"{rating}: buy {quantity} at {limit:.2f}",
            rating,
            request,
            notes,
        )

    def _buy_limit(self, notes: list[str]) -> float:
        """The reference plus the buffer, or the trader's entry when it is close and lower."""
        reference, config = self.context.reference_price, self.config
        limit = round(reference * (1 + config.limit_price_buffer_pct / 100), 2)
        entry = (self.run.trader_proposal or {}).get("entry_price")
        if isinstance(entry, (int, float)) and entry > 0:
            deviation = abs(entry - reference) / reference * 100
            if deviation <= config.max_entry_deviation_pct:
                limit = round(min(limit, entry), 2)
                notes.append(f"trader entry {entry:.2f} used")
            else:
                notes.append(
                    f"trader entry {entry:.2f} ignored ({deviation:.1f}% from reference)"
                )
        return limit

    def _protection(self, limit: float, notes: list[str]) -> ProtectionPlan:
        """The trader's stop when it is sane, else the default max loss; the PM's target."""
        config = self.config
        stop = (self.run.trader_proposal or {}).get("stop_loss")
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
        target = (self.run.portfolio_decision or {}).get("price_target")
        if isinstance(target, (int, float)) and target > limit:
            plan.take_profit_price = round(float(target), 2)
        return plan

    def sell(self) -> BridgePlan:
        rating, held = self.rating, self.context.position_quantity
        if held <= 0:
            return BridgePlan(
                BridgeAction.NONE, f"{rating} with no position (long-only)", rating
            )
        quantity = (
            held
            if rating == "Sell"
            else math.floor(held * self.config.underweight_fraction)
        )
        if quantity <= 0:
            return BridgePlan(BridgeAction.NONE, "position too small to trim", rating)
        limit = round(
            self.context.reference_price
            * (1 - self.config.limit_price_buffer_pct / 100),
            2,
        )
        request = OrderProposalCreate(
            agent_id=self.context.agent_id,
            symbol=self.run.symbol,
            side=OrderSide.SELL,
            quantity=float(quantity),
            order_type=OrderType.LIMIT,
            limit_price=limit,
            strategy_id=self.config.strategy_id,
            rationale=_rationale(self.run, rating, []),
        )
        return BridgePlan(
            BridgeAction.SELL,
            f"{rating}: sell {quantity} at {limit:.2f}",
            rating,
            request,
        )
