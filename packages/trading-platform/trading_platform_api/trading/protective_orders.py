"""Broker-held exits for filled entries.

When a buy proposal with a protection plan fills, this places a one-cancels-the-other
(OCO) sell at the broker: a take-profit limit and a stop-loss, so the stop keeps
working when the platform is down. Prices come from the plan, never from a model, and
are checked here against the broker's OCO rules before anything is sent:

* whole shares only (fractional remainders stay protected locally)
* take-profit above stop, at least ``min_gap`` apart
* each leg at least ``min_distance_pct`` away from the current price, with the price
  between them (otherwise the exit would trigger at once)

A plan with only a stop gets a take-profit at ``reward_risk`` times the stop distance
above the fill. Any alert in the broker's review blocks the order and is recorded.
A sell proposal cancels the symbol's active exits before it is submitted, so the
exit and the sell cannot both execute.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from datetime import timedelta

from ..broker.gateway import (
    BrokerGateway,
    ExitBracket,
    MCPTransportError,
    ProtectiveOrderUpdate,
    advanced_order_is_open,
)
from ..core.env import env_flag
from ..core.models import (
    OrderProposal,
    OrderSide,
    ProposalStatus,
    ProtectiveOrder,
    ProtectiveOrderStatus,
    utc_now,
)
from ..core.store import Repository

OPEN = {
    ProtectiveOrderStatus.ACTIVE,
    ProtectiveOrderStatus.PENDING_APPROVAL,
    ProtectiveOrderStatus.PARTIALLY_FILLED,
}
FILLED = {
    ProtectiveOrderStatus.TAKE_PROFIT_FILLED,
    ProtectiveOrderStatus.STOP_LOSS_FILLED,
}
CLOSED = FILLED | {ProtectiveOrderStatus.CANCELLED}
LEGACY_CANCEL_REASON = "cancelled before a sell of the position"
SELL_CANCEL_REASON = "cancellation before a sell of the position"
# Placing an exit again (after a block or a partial sell) stops after this many tries.
MAX_PROTECT_ATTEMPTS = 20


@dataclass(frozen=True)
class ProtectiveOrderConfig:
    enabled: bool = True
    min_distance_pct: float = 0.25
    min_gap: float = 0.10
    reward_risk: float = 1.0

    @classmethod
    def from_env(cls) -> "ProtectiveOrderConfig":
        return cls(
            enabled=env_flag("TRADING_PLATFORM_AUTO_PROTECT", True),
            reward_risk=float(os.getenv("TRADING_PLATFORM_PROTECT_REWARD_RISK", "1.0")),
        )


@dataclass(frozen=True)
class ExitPrices:
    quantity: float
    take_profit: float
    stop_loss: float
    reasons: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.reasons


class ProtectiveOrderService:
    def __init__(
        self,
        store: Repository,
        broker: BrokerGateway,
        config: ProtectiveOrderConfig | None = None,
    ):
        self.store = store
        self.broker = broker
        self.config = config or ProtectiveOrderConfig()

    # -- deterministic pricing -------------------------------------------------------

    def exit_prices(
        self,
        proposal: OrderProposal,
        filled_quantity: float,
        fill_price: float,
        market_price: float | None,
    ) -> ExitPrices:
        plan, reasons = proposal.protection_plan, []
        quantity = float(math.floor(filled_quantity + 1e-9))
        if quantity < 1:
            reasons.append("a broker OCO needs at least one whole filled share")
        stop = plan.stop_loss_price if plan else None
        if stop is None and plan and plan.max_loss_pct:
            stop = fill_price * (1 - plan.max_loss_pct / 100)
        if stop is None:
            return ExitPrices(
                quantity,
                0.0,
                0.0,
                ("protection plan has no stop_loss_price or max_loss_pct",),
            )
        take = (
            plan.take_profit_price
            if plan and plan.take_profit_price
            else (fill_price + (fill_price - stop) * self.config.reward_risk)
        )
        stop, take = math.floor(stop * 100) / 100, math.ceil(take * 100) / 100
        if take <= stop:
            reasons.append("take-profit must be above the stop")
        elif take - stop < self.config.min_gap - 1e-9:
            reasons.append(
                f"take-profit and stop must be at least ${self.config.min_gap:.2f} apart"
            )
        if market_price is None or market_price <= 0:
            reasons.append("no current price to check the exit legs against")
        else:
            if not stop < market_price < take:
                reasons.append(
                    f"price {market_price:g} is outside the exit band {stop:g}..{take:g}; "
                    "the exit would trigger at once"
                )
            for label, leg in (("stop", stop), ("take-profit", take)):
                if (
                    abs(leg - market_price) / market_price * 100
                    < self.config.min_distance_pct
                ):
                    reasons.append(
                        f"{label} {leg:g} is closer than {self.config.min_distance_pct}% to the "
                        f"price {market_price:g}"
                    )
        return ExitPrices(quantity, take, stop, tuple(reasons))

    # -- placing ---------------------------------------------------------------------

    def needs_exit(self, proposal: OrderProposal) -> bool:
        if not (
            proposal.side == OrderSide.BUY
            and proposal.status == ProposalStatus.FILLED
            and proposal.protection_plan is not None
            and proposal.protection_plan.required
        ):
            return False
        return proposal.protective_order is None or self._retryable(
            proposal.protective_order
        )

    def _retryable(self, order: ProtectiveOrder) -> bool:
        """An exit to place again: one blocked earlier (no quote, a band check, a broker alert
        that may have cleared), or one cancelled for a sell that left shares still held."""
        if int(order.raw.get("attempts") or 1) >= MAX_PROTECT_ATTEMPTS:
            return False
        if order.status == ProtectiveOrderStatus.BLOCKED:
            return True
        if order.status == ProtectiveOrderStatus.CANCELLED and any(
            SELL_CANCEL_REASON in r for r in order.reasons
        ):
            # Only once the sell has settled and the position was synced after it: while
            # the sell is open, a new exit could execute beside it.
            if self._open_sell(order.symbol, order.strategy_id):
                return False
            position = self.store.get_position(order.symbol)
            return (
                position is not None
                and position.quantity >= 1
                and position.updated_at > order.updated_at
            )
        return False

    def _open_sell(self, symbol: str, strategy_id) -> bool:
        settled = {
            ProposalStatus.FILLED,
            ProposalStatus.CANCELLED,
            ProposalStatus.FAILED,
            ProposalStatus.RISK_REJECTED,
        }
        return any(
            p.side == OrderSide.SELL
            and p.symbol == symbol
            and p.strategy_id == strategy_id
            and p.status not in settled
            for p in self.store.list_proposals(limit=None)
        )

    async def protect(self, proposal: OrderProposal) -> ProtectiveOrder:
        previous = proposal.protective_order
        if previous is not None and not self._retryable(previous):
            return previous
        return await self._place(proposal)

    async def restore_after_halt(self, interrupted: list[OrderProposal]):
        failures = []
        for entry in interrupted:
            try:
                result = await self._place(entry)
                if result.status == ProtectiveOrderStatus.ACTIVE:
                    continue
                reason = result.status.value
            except Exception as exc:
                # Continue restoring other entries if one broker call fails.
                reason = type(exc).__name__
            failures.append((entry.id, reason))
        for entry_id, reason in failures:
            self.store.audit(
                "protection_recovery_required", proposal_id=entry_id, reason=reason
            )

    async def _place(self, proposal: OrderProposal) -> ProtectiveOrder:
        previous = proposal.protective_order
        attempt = (
            int(previous.raw.get("attempts") or 1) + 1 if previous is not None else 1
        )
        ref_id = (
            f"oco_{proposal.id}" if attempt == 1 else f"oco_{proposal.id}_{attempt}"
        )
        snapshot = (
            self.store.get_broker_order(proposal.execution.broker_order_id)
            if proposal.execution
            else None
        )
        filled = snapshot.filled_quantity if snapshot else proposal.quantity
        if previous is not None:
            if previous.status == ProtectiveOrderStatus.CANCELLED:
                filled = min(filled, previous.quantity)
            # Protect what is still held: a partial sell may have sold some of the fill.
            from ..strategies.sleeves import book

            position = book(self.store).position(proposal.strategy_id, proposal.symbol)
            if (
                self.store.get_position(proposal.symbol)
                or self.store.sleeve_book()
                or proposal.strategy_id
            ):
                filled = min(filled, position.quantity)
        fill_price = (
            (snapshot.average_fill_price if snapshot else None)
            or proposal.limit_price
            or 0.0
        )
        if not self.broker.supports_protective_orders:
            return self._record(
                proposal,
                ProtectiveOrder(
                    symbol=proposal.symbol,
                    quantity=filled,
                    take_profit_price=0.0,
                    stop_loss_price=0.0,
                    status=ProtectiveOrderStatus.UNSUPPORTED,
                    reasons=[
                        "broker holds no protective orders; protection stays local"
                    ],
                ),
            )
        quotes = await self.broker.get_equity_quotes([proposal.symbol])
        market = quotes[0].last_trade_price or quotes[0].bid_price if quotes else None
        prices = self.exit_prices(proposal, filled, fill_price, market)
        order = ProtectiveOrder(
            symbol=proposal.symbol,
            quantity=prices.quantity,
            take_profit_price=prices.take_profit,
            stop_loss_price=prices.stop_loss,
            status=ProtectiveOrderStatus.BLOCKED,
            reasons=list(prices.reasons),
            raw={"attempts": attempt, "ref_id": ref_id},
        )
        if not prices.ok:
            return self._record(proposal, order)
        bracket = ExitBracket(
            proposal.symbol, prices.quantity, prices.take_profit, prices.stop_loss
        )
        review = await self.broker.review_protective_order(bracket)
        if not review.approved:
            order.reasons = ["broker review: " + w for w in review.warnings] or [
                "broker review not approved"
            ]
            order.raw = {**review.raw, "attempts": attempt, "ref_id": ref_id}
            return self._record(proposal, order)
        receipt = await self.broker.place_protective_order(bracket, ref_id=ref_id)
        order.broker_order_id = receipt.broker_order_id
        order.status = (
            ProtectiveOrderStatus.PENDING_APPROVAL
            if receipt.status == "pending_approval"
            else ProtectiveOrderStatus.ACTIVE
        )
        order.raw = {**receipt.raw, "attempts": attempt, "ref_id": ref_id}
        return self._record(proposal, order)

    async def protect_filled(self, limit: int = 100) -> dict:
        """Place exits for every filled, planned buy that has none yet."""
        if not self.config.enabled:
            return {"enabled": False, "placed": [], "blocked": []}
        placed, blocked = [], []
        for proposal in self.store.list_proposals(
            status=ProposalStatus.FILLED.value, limit=limit
        ):
            if not self.needs_exit(proposal):
                continue
            order = await self.protect(proposal)
            entry = {
                "proposal_id": proposal.id,
                "symbol": proposal.symbol,
                "status": order.status.value,
                "reasons": order.reasons,
            }
            (placed if order.status in OPEN else blocked).append(entry)
        return {"enabled": True, "placed": placed, "blocked": blocked}

    # -- following and cancelling ------------------------------------------------------

    async def sync(self, limit: int | None = None) -> dict:
        """Refresh every open exit from the broker and record triggered ones.

        Every proposal is looked at by default: an exit on an old entry stays live at the
        broker however many proposals came after it."""
        changed = []
        for proposal in self.store.list_proposals(limit=limit):
            order = proposal.protective_order
            if order is None or not self._is_open(order) or not order.broker_order_id:
                continue
            broker_id = await self._resolve_broker_id(proposal, order)
            if broker_id is None:
                continue
            update = await self.broker.get_protective_order(broker_id)
            if broker_id != order.broker_order_id and update.status == order.status:
                order.broker_order_id = broker_id
                self._record(proposal, order, event="protective_order_identified")
            if update.status != order.status:
                order.broker_order_id = broker_id
                order.status, order.fill_price, order.raw = (
                    update.status,
                    update.fill_price,
                    {
                        **update.raw,
                        **{
                            key: order.raw[key]
                            for key in ("ref_id", "attempts")
                            if key in order.raw
                        },
                    },
                )
                self._record(proposal, order, event="protective_order_updated")
                changed.append(
                    {
                        "proposal_id": proposal.id,
                        "symbol": order.symbol,
                        "status": order.status.value,
                        "fill_price": order.fill_price,
                    }
                )
        return {"changed": changed}

    def check_exit_fills(self, sell):
        for proposal in self.store.list_proposals(limit=None):
            order = proposal.protective_order
            if (
                order
                and proposal.strategy_id == sell.strategy_id
                and order.symbol == sell.symbol
                and order.status in FILLED
                and order.updated_at > (sell.broker_reviewed_at or sell.created_at)
            ):
                self._invalidate_sell_review(sell)
                raise ValueError(
                    "protective exit filled, refresh positions and review the sell again"
                )

    async def cancel_for_exit(
        self, sell: OrderProposal, interrupted: list[OrderProposal] | None = None
    ) -> list[str]:
        """Cancel the symbol's open exits before a sell is submitted."""
        cancelled = []
        for proposal in self.store.list_proposals(limit=None):
            order = proposal.protective_order
            if (
                proposal.strategy_id != sell.strategy_id
                or order is None
                or order.symbol != sell.symbol
            ):
                continue
            if not self._is_open(order):
                if order.status in FILLED and order.updated_at > (
                    sell.broker_reviewed_at or sell.created_at
                ):
                    self._invalidate_sell_review(sell)
                    raise ValueError(
                        f"{sell.symbol} protective exit filled; refresh positions and review the sell again"
                    )
                continue
            self.broker.check_halt()
            broker_id = await self._resolve_broker_id(proposal, order)
            if broker_id:
                await self._cancel_exit_for(sell, proposal, broker_id)
            else:
                await self._decline_exit_approval(order)
            order.status = ProtectiveOrderStatus.CANCELLED
            order.reasons = [
                reason for reason in order.reasons if reason != LEGACY_CANCEL_REASON
            ]
            order.reasons.append(f"broker confirmed {SELL_CANCEL_REASON}")
            if interrupted is not None:
                interrupted.append(proposal)
            self._record(proposal, order, event="protective_order_cancelled")
            cancelled.append(order.broker_order_id or proposal.id)
        return cancelled

    async def _cancel_exit_for(
        self, sell: OrderProposal, proposal: OrderProposal, broker_id: str
    ) -> None:
        """Cancel an exit at the broker; one that filled first blocks the sell."""
        order = proposal.protective_order
        update = await self._cancel_broker_exit(proposal, order, broker_id)
        order.broker_order_id = broker_id
        if update.status in FILLED or order.status in FILLED | {
            ProtectiveOrderStatus.PARTIALLY_FILLED
        }:
            self._invalidate_sell_review(sell)
            order.status = update.status
            order.fill_price = (
                update.fill_price if update.fill_price is not None else order.fill_price
            )
            order.raw = update.raw
            self._record(proposal, order, event="protective_order_updated")
            raise ValueError(
                f"{order.symbol} protective exit filled; refresh positions and review the sell again"
            )

    async def _decline_exit_approval(self, order: ProtectiveOrder) -> None:
        """An exit the broker never placed is gone once its approval is declined or expired."""
        approval_id = order.raw.get("approval_id")
        approval_state = (
            await self.broker.trade_approval_state(approval_id) if approval_id else None
        )
        if approval_state == "pending":
            self.broker.check_halt()
            await self.broker.decline_trade_approval(approval_id)
            approval_state = await self.broker.trade_approval_state(approval_id)
        if approval_state not in {"declined", "expired"}:
            raise ValueError(
                f"{order.symbol} protective exit approval is unresolved; sell remains blocked"
            )

    def _invalidate_sell_review(self, sell: OrderProposal) -> None:
        sell.status = ProposalStatus.PROPOSED
        sell.risk = sell.protection = sell.broker_review = sell.execution_policy = None
        sell.broker_reviewed_at = None
        sell.updated_at = utc_now()
        self.store.save_proposal(sell)
        self.store.audit(
            "sell_review_invalidated_by_protective_fill", proposal_id=sell.id
        )

    @staticmethod
    def _is_open(order: ProtectiveOrder) -> bool:
        # Older records could mark an OCO cancelled before confirmation or filled with a leg still open.
        return (
            order.status in OPEN
            or (
                order.status == ProtectiveOrderStatus.CANCELLED
                and LEGACY_CANCEL_REASON in order.reasons
            )
            or (
                order.status in FILLED
                and "advanced_order_links" in order.raw
                and advanced_order_is_open(order.raw)
            )
        )

    async def _resolve_broker_id(
        self, proposal: OrderProposal, order: ProtectiveOrder
    ) -> str | None:
        if order.broker_order_id and not order.broker_order_id.startswith("rh_ref_"):
            return order.broker_order_id
        ref_ids = {
            f"oco_{proposal.id}",
            order.raw.get("ref_id") or f"oco_{proposal.id}",
        }
        if approval_id := order.raw.get("approval_id"):
            ref_ids.add(approval_id)
        return await self.broker.find_protective_order(
            order.created_at - timedelta(minutes=5), ref_ids
        )

    async def _cancel_broker_exit(
        self, proposal: OrderProposal, order: ProtectiveOrder, broker_id: str
    ) -> ProtectiveOrderUpdate:
        update = await self.broker.get_protective_order(broker_id)
        before_cancel = update
        cancel_error = None
        if update.status in {
            ProtectiveOrderStatus.ACTIVE,
            ProtectiveOrderStatus.PARTIALLY_FILLED,
        } and update.raw.get("state") not in {"filled", "pending_cancelled"}:
            self.broker.check_halt()
            try:
                await self.broker.cancel_protective_order(broker_id)
            except (MCPTransportError, ValueError) as exc:
                cancel_error = exc
            update = await self.broker.get_protective_order(broker_id)
        partial = (
            update
            if update.status == ProtectiveOrderStatus.PARTIALLY_FILLED
            else before_cancel
        )
        if (
            partial.status == ProtectiveOrderStatus.PARTIALLY_FILLED
            and order.status != partial.status
        ):
            order.broker_order_id = broker_id
            order.status, order.fill_price, order.raw = (
                partial.status,
                partial.fill_price,
                partial.raw,
            )
            self._record(proposal, order, event="protective_order_updated")
        if update.status not in CLOSED:
            if cancel_error is not None:
                raise cancel_error
            raise ValueError(
                f"{order.symbol} protective exit is {update.status.value}; sell remains blocked"
            )
        return update

    def _record(
        self,
        proposal: OrderProposal,
        order: ProtectiveOrder,
        event: str = "protective_order_recorded",
    ) -> ProtectiveOrder:
        order.updated_at = utc_now()
        order.strategy_id = proposal.strategy_id
        if order.status in FILLED:
            from ..strategies.sleeves import protective_fill

            protective_fill(self.store, proposal, order)
        proposal.protective_order = order
        proposal.updated_at = utc_now()
        self.store.save_proposal(proposal)
        self.store.audit(
            event,
            proposal_id=proposal.id,
            symbol=order.symbol,
            status=order.status.value,
            broker_order_id=order.broker_order_id,
            quantity=order.quantity,
            take_profit_price=order.take_profit_price,
            stop_loss_price=order.stop_loss_price,
            reasons=order.reasons,
        )
        return order
