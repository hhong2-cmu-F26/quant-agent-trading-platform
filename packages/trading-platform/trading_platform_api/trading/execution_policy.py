from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import UTC

from ..core.models import ExecutionPolicyDecision, OrderProposal, OrderSide, utc_now


@dataclass(frozen=True)
class ExecutionPolicyConfig:
    allow_auto_submit: bool = False
    block_broker_warnings: bool = True
    max_reviewed_notional: float = 1_000.0
    # A person may approve long after the reviews ran; past this age they must
    # run again (buying power, positions and quotes move). 0 turns the check off.
    max_review_age_minutes: float = 60.0

    @classmethod
    def from_env(cls) -> "ExecutionPolicyConfig":
        """Policy for the API and worker.

        ``TRADING_PLATFORM_ALLOW_AUTO_SUBMIT`` decides whether the platform may approve a
        reviewed proposal for execution by itself, as the scheduled cycle does. Unset, it is
        on for the simulated brokers (mock, paper) and off for a live one, so going live
        needs an explicit opt-in. A person approving through ``/approve`` doesn't need it:
        every other check still applies to them.
        ``TRADING_PLATFORM_MAX_REVIEW_AGE_MINUTES`` (default 60) is how old the broker
        review may be when a proposal is approved.
        """
        broker = os.getenv("TRADING_PLATFORM_BROKER_GATEWAY", "mock").strip().lower()
        simulated = broker in {"", "mock", "mock_robinhood", "paper"}
        raw = os.getenv("TRADING_PLATFORM_ALLOW_AUTO_SUBMIT", "").strip().lower()
        allow = simulated if not raw else raw in {"1", "true", "yes", "on"}
        return cls(
            allow_auto_submit=allow,
            block_broker_warnings=os.getenv(
                "TRADING_PLATFORM_BLOCK_BROKER_WARNINGS", "true"
            )
            .strip()
            .lower()
            not in {"0", "false", "no", "off"},
            max_reviewed_notional=float(
                os.getenv("TRADING_PLATFORM_MAX_REVIEWED_NOTIONAL", "1000")
            ),
            max_review_age_minutes=float(
                os.getenv("TRADING_PLATFORM_MAX_REVIEW_AGE_MINUTES", "60")
            ),
        )


class ExecutionPolicy:
    """Final deterministic gate between broker review and live submission."""

    def __init__(self, config: ExecutionPolicyConfig | None = None):
        self.config = config or ExecutionPolicyConfig()

    def evaluate(
        self, proposal: OrderProposal, approved_by: str | None = None
    ) -> ExecutionPolicyDecision:
        """Judge a reviewed proposal.

        ``approved_by`` names the person approving it by hand. Without one the
        approval is automatic and needs ``allow_auto_submit``; with one, that check
        is the person's, and the rest still apply.
        """
        approved_by = (approved_by or "").strip() or None
        reasons: list[str] = []
        checks: dict[str, object] = {
            "approval": "manual" if approved_by else "automatic",
            "allow_auto_submit": self.config.allow_auto_submit,
            "block_broker_warnings": self.config.block_broker_warnings,
            "max_reviewed_notional": self.config.max_reviewed_notional,
            "max_review_age_minutes": self.config.max_review_age_minutes,
        }

        if not proposal.risk or not proposal.risk.approved:
            reasons.append("risk review is not approved")

        if not proposal.protection or not proposal.protection.approved:
            reasons.append("protection review is not approved")

        if not proposal.broker_review:
            reasons.append("broker review is required")
        elif not proposal.broker_review.approved:
            reasons.append("broker review is not approved")
        else:
            reviewed_notional = proposal.broker_review.estimated_notional
            checks["reviewed_notional"] = reviewed_notional
            if (
                reviewed_notional is not None
                and reviewed_notional > self.config.max_reviewed_notional
            ):
                reasons.append("reviewed notional exceeds execution policy limit")
            if self.config.block_broker_warnings and proposal.broker_review.warnings:
                checks["broker_warnings"] = proposal.broker_review.warnings
                reasons.append("broker review returned warnings")
            if self.config.max_review_age_minutes > 0:
                reviewed_at = proposal.broker_reviewed_at
                if reviewed_at is None:
                    reasons.append(
                        "broker review has no time; review the proposal again"
                    )
                else:
                    if reviewed_at.tzinfo is None:
                        reviewed_at = reviewed_at.replace(tzinfo=UTC)
                    age = (utc_now() - reviewed_at).total_seconds() / 60
                    checks["review_age_minutes"] = round(age, 1)
                    if age > self.config.max_review_age_minutes:
                        reasons.append(
                            "reviews are older than "
                            f"{self.config.max_review_age_minutes:g} minutes; "
                            "review the proposal again"
                        )

        if proposal.credit_tier:
            checks["credit_tier"] = proposal.credit_tier
        if approved_by:
            checks["approved_by"] = approved_by
        elif not self.config.allow_auto_submit:
            reasons.append("manual execution approval required")
        elif proposal.credit_tier == "watch":
            # A key on watch (docs/agent-credit.md, M.4) trades only with a person's yes.
            reasons.append("credit tier watch: a person must approve this proposal")
        elif proposal.credit_tier == "probation" and proposal.side == OrderSide.BUY:
            reasons.append("credit tier probation: shadow only, no buys")

        return ExecutionPolicyDecision(
            approved=not reasons, reasons=reasons, checks=checks
        )
