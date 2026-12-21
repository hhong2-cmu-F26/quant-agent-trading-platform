from __future__ import annotations

import asyncio

from ..broker.gateway import BrokerGateway
from ..broker.halt import HaltGuard, TradingHalted
from .execution_policy import ExecutionPolicy
from ..core.models import (
    OrderProposal,
    OrderProposalCreate,
    OrderSide,
    ProposalStatus,
    utc_now,
)
from .protection import ProtectionService
from .risk import RiskEngine
from .mandate import MandateGuard, MandateRefusal
from ..core.store import Repository


class OrderWorkflow:
    def __init__(
        self,
        store: Repository,
        risk: RiskEngine,
        broker: BrokerGateway,
        execution_policy: ExecutionPolicy | None = None,
    ):
        self.store = store
        from ..strategies.registry import registry

        registry(store, broker.broker_name)
        self.risk = risk
        self.mandate = MandateGuard(store, broker)
        self.mandate.workflow = self
        self.broker = broker
        broker.automation_mandate = self.mandate
        broker.halt_guard = HaltGuard(store, broker.broker_name)
        self.execution_policy = execution_policy or ExecutionPolicy()
        self.protection = ProtectionService(store)
        from .protective_orders import ProtectiveOrderConfig, ProtectiveOrderService

        self.protective = ProtectiveOrderService(
            store, broker, ProtectiveOrderConfig.from_env()
        )

    def create_proposal(self, request: OrderProposalCreate) -> OrderProposal:
        return self._save_proposal(self._prepare_proposal(request))

    def _save_proposal(self, proposal):
        self.store.add_proposal(proposal)
        self.store.audit(
            "order_proposed", proposal_id=proposal.id, agent_id=proposal.agent_id
        )
        return proposal

    def record_research_plan(
        self,
        run_id: str,
        request: OrderProposalCreate | None,
        outcome: str,
        *,
        crosses=(),
    ) -> tuple[str | None, bool]:
        proposal = self._prepare_proposal(request) if request is not None else None
        if proposal is not None:
            proposal.research_run_id = run_id
            proposal.cross_strategies = list(crosses)
        proposal_id, recorded = self.store.record_research_plan(
            run_id, proposal, outcome
        )
        if recorded and proposal is not None:
            self.store.audit(
                "order_proposed", proposal_id=proposal.id, agent_id=proposal.agent_id
            )
        return proposal_id, recorded

    def _prepare_proposal(self, request: OrderProposalCreate) -> OrderProposal:
        if not self.store.get_agent(request.agent_id):
            raise ValueError("agent not found")
        if request.strategy_id in {
            "ranked_momentum_us_v1",
            "ranked_momentum_llm_review_v1",
        }:
            raise ValueError(
                "ranked momentum requires the validated paper rebalance route"
            )
        if request.strategy_id:
            from ..strategies.registry import registry

            spec = registry(self.store).entries.get(request.strategy_id)
            if not spec or (request.side == "buy" and spec.mode in ("shadow", "off")):
                raise ValueError("strategy is not enabled for proposals")
        self.broker.capabilities.require(request.instrument)
        proposal = OrderProposal(**request.model_dump())
        proposal.symbol = proposal.symbol.strip().upper()
        return proposal

    def risk_review(self, proposal_id: str) -> OrderProposal:
        proposal = self._get(proposal_id)
        self.broker.capabilities.require(proposal.instrument)
        decision = self.risk.review(proposal)
        from ..strategies.sleeves import guard

        try:
            guard(self.mandate, proposal)
        except MandateRefusal as exc:
            decision.approved = False
            decision.reasons.append(str(exc))
        self.mandate.review(proposal, decision)
        proposal.risk = decision
        proposal.status = (
            ProposalStatus.RISK_APPROVED
            if decision.approved
            else ProposalStatus.RISK_REJECTED
        )
        proposal.updated_at = utc_now()
        self.store.save_proposal(proposal)
        self.store.audit(
            "order_risk_reviewed",
            proposal_id=proposal.id,
            approved=decision.approved,
            reasons=decision.reasons,
        )
        return proposal

    def protection_review(self, proposal_id: str) -> OrderProposal:
        proposal = self._get(proposal_id)
        self.protection.review(proposal)
        return self._get(proposal_id)

    async def broker_review(self, proposal_id: str) -> OrderProposal:
        proposal = self._get(proposal_id)
        if proposal.status != ProposalStatus.RISK_APPROVED:
            raise ValueError("proposal must be risk approved before broker review")
        reviewed_at = utc_now()
        self.broker.capabilities.require(proposal.instrument)
        review = await self.broker.review_equity_order(proposal)
        proposal.broker_review = review
        proposal.broker_reviewed_at = reviewed_at
        proposal.status = ProposalStatus.BROKER_REVIEWED
        proposal.updated_at = utc_now()
        self.store.save_proposal(proposal)
        self.store.audit(
            "order_broker_reviewed",
            proposal_id=proposal.id,
            approved=review.approved,
            warnings=review.warnings,
        )
        return proposal

    def policy_review(self, proposal_id: str) -> OrderProposal:
        proposal = self._get(proposal_id)
        decision = self.execution_policy.evaluate(proposal)
        proposal.execution_policy = decision
        proposal.updated_at = utc_now()
        self.store.save_proposal(proposal)
        self.store.audit(
            "order_execution_policy_reviewed",
            proposal_id=proposal.id,
            approved=decision.approved,
            reasons=decision.reasons,
        )
        return proposal

    def approve_for_execution(
        self, proposal_id: str, approved_by: str | None = None
    ) -> OrderProposal:
        """Approve a reviewed proposal for submission.

        ``approved_by`` names the person approving it by hand (the API's ``/approve``).
        Without it the policy must permit automatic approval.
        Either way the risk, protection and
        broker reviews must have passed and the policy's other checks apply.
        """
        with self.mandate.reservation_lock():
            return self._approve(proposal_id, (approved_by or "").strip() or None)

    def _approve(self, proposal_id, approved_by):
        proposal = self._get(proposal_id)
        upgrade = (
            approved_by
            and proposal.status == ProposalStatus.APPROVED_FOR_EXECUTION
            and proposal.execution_policy
            and (
                (
                    proposal.execution_policy.checks.get("paper_automatic")
                    and self.broker.broker_name == "paper"
                )
                or (
                    proposal.side == OrderSide.BUY
                    and not proposal.execution_policy.checks.get("approved_by")
                )
            )
            and not proposal.dispatch_reserved_at
            and not proposal.execution
        )
        if proposal.status != ProposalStatus.BROKER_REVIEWED and not upgrade:
            raise ValueError("proposal must be broker reviewed before approval")
        if not proposal.broker_review or not proposal.broker_review.approved:
            raise ValueError("broker review did not approve proposal")
        decision = self.execution_policy.evaluate(proposal, approved_by=approved_by)
        proposal.execution_policy = decision
        if not decision.approved:
            if upgrade:
                proposal.status = ProposalStatus.BROKER_REVIEWED
            proposal.updated_at = utc_now()
            self.store.save_proposal(proposal)
            self.store.audit(
                "order_execution_policy_blocked",
                proposal_id=proposal.id,
                reasons=decision.reasons,
                approved_by=approved_by,
            )
            raise ValueError(
                f"execution policy blocked proposal: {', '.join(decision.reasons)}"
            )
        proposal.status = ProposalStatus.APPROVED_FOR_EXECUTION
        proposal.updated_at = utc_now()
        self.store.save_proposal(proposal)
        self.store.audit(
            "order_approved_for_execution",
            proposal_id=proposal.id,
            approval="manual" if approved_by else "automatic",
            approved_by=approved_by,
        )
        return proposal

    async def submit(
        self, proposal_id: str, *, automatic: OrderProposal | None = None
    ) -> OrderProposal:
        proposal = self._get(proposal_id)
        if proposal.strategy_id in {
            "ranked_momentum_us_v1",
            "ranked_momentum_llm_review_v1",
        }:
            from ..strategies.sleeves import guard

            guard(self.mandate, proposal)
        if automatic is not None and proposal != automatic:
            raise MandateRefusal("approval_changed")
        if proposal.status != ProposalStatus.APPROVED_FOR_EXECUTION:
            raise ValueError("proposal must be approved for execution")
        if proposal.side == OrderSide.SELL:
            self.protective.check_exit_fills(proposal)
        if not proposal.execution_policy or not proposal.execution_policy.approved:
            raise ValueError("proposal must have approved execution policy")
        marked = bool(proposal.execution_policy.checks.get("paper_automatic"))
        if marked != (automatic is not None) or (
            marked and (self.broker.broker_name != "paper" or not self.mandate.enabled)
        ):
            raise ValueError(
                "automatic approvals require the paper execution worker or manual reapproval"
            )
        if not proposal.protection or not proposal.protection.approved:
            # approvals from before the policy checked protection
            raise ValueError("proposal must have an approved protection review")
        if (
            proposal.side == OrderSide.BUY
            and not self.execution_policy.config.allow_auto_submit
            and not proposal.execution_policy.checks.get("approved_by")
        ):
            raise ValueError("manual execution approval required")
        self.broker.check_halt()
        receipt = await self.mandate.dispatch(proposal, self._dispatch)
        proposal.execution = receipt
        proposal.status = ProposalStatus.SUBMITTED
        proposal.updated_at = utc_now()
        self.store.save_proposal(proposal)
        self.store.audit(
            "order_submitted",
            proposal_id=proposal.id,
            broker_order_id=receipt.broker_order_id,
            broker_status=receipt.status,
        )
        return proposal

    async def _dispatch(self, proposal):
        self.broker.check_halt()
        interrupted = []
        dispatching = False
        try:
            if (
                proposal.side == OrderSide.SELL
                and self.broker.supports_protective_orders
            ):
                cancelled = await self.protective.cancel_for_exit(proposal, interrupted)
                if cancelled:
                    self.store.audit(
                        "exits_cancelled_for_sell",
                        proposal_id=proposal.id,
                        cancelled=cancelled,
                    )
            dispatching = True
            return await self.broker.place_equity_order(proposal)
        except (Exception, asyncio.CancelledError) as exc:
            # An error cancelling a protective exit precedes ordinary dispatch.
            if not dispatching and proposal.dispatch_reserved_at is not None:
                proposal.dispatch_reserved_at = None
                proposal.automatic_notional = None
                if not interrupted:
                    self.store.save_proposal(proposal)
            # Never replace an exit if a sell might already be in flight.
            if dispatching and not isinstance(exc, (TradingHalted, MandateRefusal)):
                raise
            if not interrupted and not isinstance(exc, TradingHalted):
                raise
            if interrupted:
                proposal.status = ProposalStatus.FAILED
                proposal.updated_at = utc_now()
                try:
                    self.store.save_proposal(proposal)
                finally:
                    await asyncio.shield(
                        self.protective.restore_after_halt(interrupted)
                    )
            if isinstance(exc, TradingHalted):
                self.store.audit("submission_halted", proposal_id=proposal.id)
            raise

    async def cancel(self, proposal_id: str) -> OrderProposal:
        proposal = self._get(proposal_id)
        if proposal.status != ProposalStatus.SUBMITTED:
            raise ValueError("proposal must be submitted before cancellation")
        if not proposal.execution:
            raise ValueError("proposal has no broker order to cancel")
        receipt = await self.broker.cancel_equity_order(
            proposal.execution.broker_order_id
        )
        if self.mandate.enabled and receipt.status not in {"cancelled", "canceled"}:
            # A cancel request may race a fill. Keep syncing the original order.
            self.store.audit(
                "order_cancel_requested",
                proposal_id=proposal.id,
                broker_status=receipt.status,
            )
            return proposal
        proposal.execution = receipt
        proposal.status = ProposalStatus.CANCELLED
        proposal.updated_at = utc_now()
        self.store.save_proposal(proposal)
        self.store.audit(
            "order_cancelled",
            proposal_id=proposal.id,
            broker_order_id=receipt.broker_order_id,
            broker_status=receipt.status,
        )
        return proposal

    def _get(self, proposal_id: str) -> OrderProposal:
        proposal = self.store.get_proposal(proposal_id)
        if not proposal:
            raise ValueError("proposal not found")
        return proposal
