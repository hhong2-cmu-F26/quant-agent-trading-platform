from __future__ import annotations

from math import isfinite

from ..broker.halt import HaltGuard

from ..core.models import (
    BrokerOrderSnapshot,
    BrokerOrderStatus,
    OrderSide,
    PortfolioPosition,
    ProposalStatus,
    utc_now,
)
from ..core.store import Repository


class ReconciliationService:
    """Apply broker-observed order truth to proposals and positions."""

    def __init__(self, store: Repository):
        self.store = store

    def reconcile_order(self, snapshot: BrokerOrderSnapshot):
        from ..strategies.sleeves import lock

        with lock(self.store):
            return self._reconcile(snapshot)

    def _reconcile(self, snapshot):
        proposal = self.store.get_proposal(snapshot.proposal_id)
        if not proposal:
            raise ValueError("proposal not found")
        if (
            proposal.execution
            and proposal.execution.broker_order_id != snapshot.broker_order_id
        ):
            self._mismatch("broker order id does not match proposal execution")

        normalized = self._normalize_snapshot(snapshot)
        if (
            normalized.symbol != proposal.symbol.upper()
            or normalized.side != proposal.side
        ):
            self._mismatch("broker symbol or side does not match proposal")
        previous = self.store.get_broker_order(normalized.broker_order_id)
        incremental_fill = normalized.filled_quantity
        if previous:
            incremental_fill -= previous.filled_quantity
        if incremental_fill < -1e-12:
            self._mismatch("filled quantity cannot decrease")

        self._increment(proposal, normalized, previous, incremental_fill)

        proposal.status = self._proposal_status(normalized.status)
        proposal.updated_at = utc_now()
        self.store.save_proposal(proposal)
        self.store.audit(
            "order_reconciled",
            proposal_id=proposal.id,
            broker_order_id=normalized.broker_order_id,
            broker_status=normalized.status,
            filled_quantity=normalized.filled_quantity,
            incremental_fill=incremental_fill,
        )
        return proposal

    def _increment(self, proposal, normalized, previous, incremental_fill):
        if incremental_fill > 1e-12 and normalized.average_fill_price is not None:
            from ..strategies.sleeves import apply

            cost = normalized.average_fill_price * normalized.filled_quantity
            if previous:
                cost -= (previous.average_fill_price or 0) * previous.filled_quantity
            price = cost / incremental_fill
            if not isfinite(price) or price <= 0:
                self._mismatch("invalid incremental fill price")
            if normalized.side == OrderSide.SELL:
                current = self.store.get_position(normalized.symbol)
                if not current or current.quantity + 1e-12 < incremental_fill:
                    self._mismatch("sell fill exceeds current position")
            try:
                ledger = apply(self.store, proposal, incremental_fill, price)
            except ValueError as exc:
                self._mismatch(str(exc))
            position = self._apply_fill(
                normalized.model_copy(update={"average_fill_price": price}),
                incremental_fill,
            )

            self.store.save_fill(normalized, position, ledger)
        else:
            self.store.save_broker_order(normalized)

    def _mismatch(self, reason):
        from ..ops.automation import trip

        HaltGuard(self.store).halt("reconciliation", reason)
        trip(self.store, "reconciliation")
        raise ValueError(reason)

    def _normalize_snapshot(self, snapshot: BrokerOrderSnapshot) -> BrokerOrderSnapshot:
        symbol = snapshot.symbol.strip().upper()
        if not symbol:
            raise ValueError("symbol is required")
        if snapshot.submitted_quantity <= 0 or not isfinite(
            snapshot.submitted_quantity
        ):
            raise ValueError("submitted quantity must be positive")
        if snapshot.filled_quantity < 0 or not isfinite(snapshot.filled_quantity):
            raise ValueError("filled quantity must be non-negative")
        if snapshot.filled_quantity > snapshot.submitted_quantity + 1e-12:
            raise ValueError("filled quantity exceeds submitted quantity")
        if snapshot.filled_quantity > 0 and (
            snapshot.average_fill_price is None or snapshot.average_fill_price <= 0
        ):
            raise ValueError("average fill price is required for fills")
        snapshot.symbol = symbol
        return snapshot

    def _apply_fill(
        self, snapshot: BrokerOrderSnapshot, incremental_fill: float
    ) -> PortfolioPosition:
        price = float(snapshot.average_fill_price or 0)
        existing = self.store.get_position(snapshot.symbol)
        current = (
            existing.model_copy()
            if existing
            else PortfolioPosition(symbol=snapshot.symbol, quantity=0, average_price=0)
        )
        if snapshot.side == OrderSide.BUY:
            cost = current.quantity * current.average_price + incremental_fill * price
            current.quantity += incremental_fill
            current.average_price = cost / current.quantity
        else:
            from ..strategies.sleeves import remaining

            current.quantity = remaining(current.quantity, incremental_fill)
        current.updated_at = utc_now()
        return current

    def _proposal_status(self, status: BrokerOrderStatus) -> ProposalStatus:
        if status == BrokerOrderStatus.FILLED:
            return ProposalStatus.FILLED
        if status == BrokerOrderStatus.CANCELLED:
            return ProposalStatus.CANCELLED
        if status in {BrokerOrderStatus.REJECTED, BrokerOrderStatus.FAILED}:
            return ProposalStatus.FAILED
        return ProposalStatus.SUBMITTED
