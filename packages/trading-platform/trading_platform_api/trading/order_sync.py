from __future__ import annotations

from ..broker.gateway import BrokerGateway
from ..broker.halt import HaltGuard
from ..core.models import ProposalStatus
from .reconciliation import ReconciliationService
from ..core.store import Repository


class BrokerOrderSyncService:
    """Polls broker order truth for submitted proposals and reconciles fills."""

    def __init__(self, store: Repository, broker: BrokerGateway, protective=None):
        from .protective_orders import ProtectiveOrderConfig, ProtectiveOrderService

        self.store = store
        self.broker = broker
        broker.halt_guard = HaltGuard(store, broker.broker_name)
        self.reconciliation = ReconciliationService(store)
        self.protective = protective or ProtectiveOrderService(
            store, broker, ProtectiveOrderConfig.from_env()
        )

    async def sync_submitted(self, limit: int | None = 50) -> dict:
        proposals = self.store.list_proposals(
            status=ProposalStatus.SUBMITTED.value, limit=limit
        )
        reconciled = []
        skipped = []
        for proposal in proposals:
            if not proposal.execution:
                skipped.append(
                    {"proposal_id": proposal.id, "reason": "missing execution receipt"}
                )
                continue
            snapshot = await self.broker.get_equity_order(proposal)
            updated = self.reconciliation.reconcile_order(snapshot)
            reconciled.append(
                {
                    "proposal_id": updated.id,
                    "broker_order_id": snapshot.broker_order_id,
                    "broker_status": snapshot.status.value,
                    "filled_quantity": snapshot.filled_quantity,
                }
            )

        # A filled, planned buy gets its broker-held exit; open exits are refreshed.
        exits = await self.protective.protect_filled()
        exit_updates = (
            await self.protective.sync()
            if self.broker.supports_protective_orders
            else {"changed": []}
        )

        self.store.audit(
            "broker_orders_synced",
            checked=len(proposals),
            reconciled=len(reconciled),
            skipped=len(skipped),
        )
        return {
            "checked": len(proposals),
            "reconciled": len(reconciled),
            "skipped": skipped,
            "orders": reconciled,
            "exits": exits,
            "exit_updates": exit_updates["changed"],
        }
