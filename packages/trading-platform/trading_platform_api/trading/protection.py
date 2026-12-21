from __future__ import annotations

from dataclasses import dataclass

from ..core.models import OrderProposal, OrderSide, ProtectionDecision, utc_now
from ..core.store import Repository


@dataclass(frozen=True)
class ProtectionConfig:
    max_entry_loss_pct: float = 10.0


class ProtectionService:
    """Broker-agnostic protection review before live order execution.

    For the current equities workflow this stores an explicit protection decision:
    buy entries need an exit/risk plan, while sell orders are checked as exits
    against existing local position quantity. Future derivatives adapters can
    map this same contract to stop loss, take profit, reduceOnly, and funding
    checks.
    """

    def __init__(self, store: Repository, config: ProtectionConfig | None = None):
        self.store = store
        self.config = config or ProtectionConfig()

    def review(self, proposal: OrderProposal) -> ProtectionDecision:
        if proposal.side == OrderSide.BUY:
            decision = self._review_buy(proposal)
        elif proposal.side == OrderSide.SELL:
            decision = self._review_sell(proposal)
        else:
            decision = ProtectionDecision(
                approved=False, reasons=[f"unsupported side: {proposal.side}"]
            )

        proposal.protection = decision
        proposal.updated_at = utc_now()
        self.store.save_proposal(proposal)
        self.store.audit(
            "order_protection_reviewed",
            proposal_id=proposal.id,
            approved=decision.approved,
            reasons=decision.reasons,
        )
        return decision

    def _review_buy(self, proposal: OrderProposal) -> ProtectionDecision:
        reasons: list[str] = []
        checks: dict = {
            "side": proposal.side.value,
            "protection_required": True,
            "max_entry_loss_pct": self.config.max_entry_loss_pct,
        }
        plan = proposal.protection_plan
        if not plan or not plan.required:
            reasons.append("buy entry requires an explicit protection plan")
            return ProtectionDecision(approved=False, reasons=reasons, checks=checks)

        reference_price = proposal.limit_price
        if reference_price is None or reference_price <= 0:
            reasons.append("limit price is required to validate entry protection")
            return ProtectionDecision(approved=False, reasons=reasons, checks=checks)

        checks["reference_price"] = reference_price
        if plan.stop_loss_price is None and plan.max_loss_pct is None:
            reasons.append("protection plan requires stop_loss_price or max_loss_pct")
        if plan.stop_loss_price is not None:
            reasons += self._stop_loss_reasons(
                plan.stop_loss_price, reference_price, checks
            )
        if plan.max_loss_pct is not None:
            checks["max_loss_pct"] = plan.max_loss_pct
            if plan.max_loss_pct <= 0:
                reasons.append("max loss percent must be positive")
            elif plan.max_loss_pct > self.config.max_entry_loss_pct:
                reasons.append("max loss percent exceeds configured protection limit")
        if plan.take_profit_price is not None:
            checks["take_profit_price"] = plan.take_profit_price
            if plan.take_profit_price <= reference_price:
                reasons.append("buy take profit must be above entry reference price")

        return ProtectionDecision(approved=not reasons, reasons=reasons, checks=checks)

    def _stop_loss_reasons(
        self, stop_loss_price: float, reference_price: float, checks: dict
    ) -> list[str]:
        """A buy's stop must sit below the entry, within the entry loss limit."""
        checks["stop_loss_price"] = stop_loss_price
        if stop_loss_price <= 0:
            return ["stop loss price must be positive"]
        if stop_loss_price >= reference_price:
            return ["buy stop loss must be below entry reference price"]
        entry_loss_pct = ((reference_price - stop_loss_price) / reference_price) * 100
        checks["entry_loss_pct"] = entry_loss_pct
        if entry_loss_pct > self.config.max_entry_loss_pct:
            return ["entry loss exceeds configured protection limit"]
        return []

    def _review_sell(self, proposal: OrderProposal) -> ProtectionDecision:
        reasons: list[str] = []
        from ..strategies.sleeves import book

        position = book(self.store).position(proposal.strategy_id, proposal.symbol)
        checks = {
            "side": proposal.side.value,
            "position_quantity": position.quantity if position else 0.0,
            "exit_quantity": proposal.quantity,
        }
        if not position or position.quantity <= 0:
            reasons.append("sell exit requires an existing position")
        elif proposal.quantity <= 0:
            reasons.append("sell exit quantity must be positive")
        elif proposal.quantity > position.quantity + 1e-12:
            reasons.append("sell exit quantity exceeds current position")

        return ProtectionDecision(approved=not reasons, reasons=reasons, checks=checks)
