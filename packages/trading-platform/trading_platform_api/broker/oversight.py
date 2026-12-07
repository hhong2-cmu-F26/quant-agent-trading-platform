"""What the broker is doing that the order workflow did not ask for, or still waits on.

* Pending approvals: orders sent to the customer's broker app to approve. One that
  waits longer than ``max_approval_age_minutes`` is declined, so a stale order cannot
  execute at a price the platform no longer wants.
* Unknown agent orders: agent-initiated orders at the broker that no proposal or
  protective order accounts for (placed by another agent, or lost by this one).
  Live safety treats any as a blocker.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from .gateway import BrokerGateway
from ..core.models import TradeApproval, utc_now
from ..core.store import Repository


@dataclass(frozen=True)
class OversightConfig:
    max_approval_age_minutes: float = 30.0
    agent_order_lookback_days: int = 7

    @classmethod
    def from_env(cls) -> "OversightConfig":
        return cls(
            max_approval_age_minutes=float(
                os.getenv("TRADING_PLATFORM_MAX_APPROVAL_AGE_MINUTES", "30")
            ),
            agent_order_lookback_days=int(
                os.getenv("TRADING_PLATFORM_AGENT_ORDER_LOOKBACK_DAYS", "7")
            ),
        )


class BrokerOversightService:
    def __init__(
        self,
        store: Repository,
        broker: BrokerGateway,
        config: OversightConfig | None = None,
    ):
        self.store = store
        self.broker = broker
        self.config = config or OversightConfig()

    # -- approvals ----------------------------------------------------------------

    def is_stale(self, approval: TradeApproval, now: datetime) -> bool:
        if approval.state != "pending" or approval.created_at is None:
            return False
        created = (
            approval.created_at
            if approval.created_at.tzinfo
            else approval.created_at.replace(tzinfo=UTC)
        )
        return now - created > timedelta(minutes=self.config.max_approval_age_minutes)

    async def approvals(self, now: datetime | None = None) -> dict:
        now = now or utc_now()
        approvals = await self.broker.list_trade_approvals()
        return {
            "approvals_required": await self.broker.trade_approvals_required(),
            "max_age_minutes": self.config.max_approval_age_minutes,
            "approvals": [
                {
                    **a.model_dump(mode="json", exclude={"raw"}),
                    "stale": self.is_stale(a, now),
                }
                for a in approvals
            ],
        }

    async def decline(
        self, approval_id: str, reason: str = "declined by operator"
    ) -> dict:
        result = await self.broker.decline_trade_approval(approval_id)
        self.store.audit(
            "trade_approval_declined", approval_id=approval_id, reason=reason
        )
        return {"approval_id": approval_id, "declined": True, "broker": result}

    async def decline_stale(self, now: datetime | None = None) -> dict:
        now = now or utc_now()
        declined = []
        for approval in await self.broker.list_trade_approvals():
            if self.is_stale(approval, now):
                await self.decline(
                    approval.approval_id,
                    reason=f"pending longer than {self.config.max_approval_age_minutes:g} minutes",
                )
                declined.append(approval.approval_id)
        return {"declined": declined}

    # -- unknown agent orders ------------------------------------------------------

    def _known_ids(self) -> set[str]:
        known: set[str] = set()
        for proposal in self.store.list_proposals(limit=10_000):
            if proposal.execution:
                known.add(proposal.execution.broker_order_id)
            if proposal.protective_order and proposal.protective_order.broker_order_id:
                known.add(proposal.protective_order.broker_order_id)
                for link in (
                    proposal.protective_order.raw.get("advanced_order_links") or []
                ):
                    if not isinstance(link, dict):
                        continue
                    leg = (
                        link.get("order") if isinstance(link.get("order"), dict) else {}
                    )
                    leg_id = leg.get("id") or link.get("order_id")
                    if leg_id:
                        known.add(str(leg_id))
        known.update(
            o.broker_order_id for o in self.store.list_broker_orders(limit=10_000)
        )
        return known

    async def unknown_agent_orders(
        self, now: datetime | None = None
    ) -> list[dict] | None:
        """Agent-initiated broker orders no proposal accounts for; None if the broker cannot list them."""
        since = (now or utc_now()) - timedelta(
            days=self.config.agent_order_lookback_days
        )
        orders = await self.broker.list_agent_orders(since)
        if orders is None:
            return None
        known = self._known_ids()
        unknown = [
            {
                "id": o.get("id"),
                "symbol": o.get("symbol"),
                "side": o.get("side"),
                "quantity": o.get("quantity"),
                "state": o.get("state"),
                "created_at": o.get("created_at"),
            }
            for o in orders
            if str(o.get("id")) not in known
        ]
        if unknown:
            self.store.audit(
                "unknown_agent_orders_found",
                count=len(unknown),
                order_ids=[u["id"] for u in unknown],
            )
        return unknown
