"""One trading cycle for a watchlist, end to end, with every gate in place.

    portfolio sync -> data ingest -> live safety check (abort on errors)
    -> research per symbol -> bridge to proposals
    -> risk -> protection -> broker review -> execution policy
    -> reconcile submitted orders

The cycle never submits an order. A proposal the policy approves is marked
approved for execution. Eligible paper approvals are checked again at dispatch.
Other orders require manual approval and submission.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

from ..trading.order_sync import BrokerOrderSyncService
from ..data.date_window import market_today
from ..data.ingestion import BarIngestionService
from ..trading.live_safety import LiveSafetyService
from ..trading.orders import OrderWorkflow
from ..trading.portfolio_sync import PortfolioSyncService
from ..research.bridge.service import ResearchBridgeService
from ..research.service import ResearchService, RunOptions

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PipelineConfig:
    max_symbols: int = 10
    selection: dict = field(default_factory=dict)
    benchmark: str = "SPY"
    ingest_lookback_days: int = 400
    abort_on_safety_errors: bool = True


class PipelineService:
    def __init__(
        self,
        workflow: OrderWorkflow,
        research: ResearchService,
        ingestion: BarIngestionService,
        bridge: ResearchBridgeService | None = None,
    ):
        self.workflow = workflow
        self.store = workflow.store
        self.research = research
        self.ingestion = ingestion
        self.bridge = bridge or ResearchBridgeService(workflow)
        # Defaults; a caller tunes a service by replacing it after construction.
        self.config = PipelineConfig()
        self.portfolio_sync = PortfolioSyncService(self.store, workflow.broker)
        self.order_sync = BrokerOrderSyncService(self.store, workflow.broker)
        self.safety = LiveSafetyService(self.store, workflow.broker)
        from ..broker.oversight import BrokerOversightService, OversightConfig

        self.oversight = BrokerOversightService(
            self.store, workflow.broker, OversightConfig.from_env()
        )

    def run_cycle(
        self,
        watchlist: list[str],
        agent_id: str,
        trade_date: str | None = None,
        analysts: list[str] | None = None,
    ) -> dict[str, Any]:
        symbols = list(
            dict.fromkeys(s.strip().upper() for s in watchlist if s and s.strip())
        )
        if not symbols:
            raise ValueError("watchlist is empty")
        if len(symbols) > self.config.max_symbols:
            raise ValueError(
                f"watchlist has {len(symbols)} symbols; the limit is {self.config.max_symbols}"
            )
        trade_date = trade_date or market_today()
        summary: dict[str, Any] = {
            "trade_date": trade_date,
            "symbols": symbols,
            "steps": {},
            "results": [],
        }
        self.store.audit(
            "pipeline_cycle_started", trade_date=trade_date, symbols=symbols
        )

        summary["steps"]["portfolio_sync"] = self._step(
            lambda: {
                "position_count": asyncio.run(self.portfolio_sync.sync())[
                    "position_count"
                ]
            }
        )
        summary["steps"]["ingest"] = self._step(
            lambda: self._ingest(symbols, trade_date)
        )
        # An order the customer has not approved in time should not execute at a stale price.
        summary["steps"]["stale_approvals"] = self._step(
            lambda: asyncio.run(self.oversight.decline_stale())
        )

        safety = asyncio.run(self.safety.check())
        summary["steps"]["live_safety"] = {
            "passed": safety.passed,
            "issues": [i.code for i in safety.issues],
        }
        if not safety.passed and self.config.abort_on_safety_errors:
            summary["aborted"] = "live safety check failed"
            self.store.audit(
                "pipeline_cycle_aborted",
                trade_date=trade_date,
                reason=summary["aborted"],
                issues=summary["steps"]["live_safety"]["issues"],
            )
            return summary

        for symbol in symbols:
            summary["results"].append(
                self._symbol(symbol, agent_id, trade_date, analysts)
            )

        summary["steps"]["reconcile"] = self._step(
            lambda: {
                k: v
                for k, v in asyncio.run(self.order_sync.sync_submitted()).items()
                if k in {"reconciled", "exits", "exit_updates"}
            }
        )
        summary["aborted"] = None
        self.store.audit(
            "pipeline_cycle_completed",
            had_error=any("error" in r for r in summary["results"]),
            trade_date=trade_date,
            safety_passed=safety.passed,
            safety_issues=summary["steps"]["live_safety"]["issues"],
            ratings={r["symbol"]: r.get("rating") for r in summary["results"]},
            proposals=[
                r["proposal_id"] for r in summary["results"] if r.get("proposal_id")
            ],
        )
        from .automation import evaluate

        evaluate(self.workflow)
        return summary

    def _ingest(self, symbols: list[str], trade_date: str) -> dict[str, Any]:
        memory = getattr(self.research, "memory", None)
        benchmarks = (
            {memory.benchmark_for(s) for s in symbols} if memory is not None else set()
        ) or {self.config.benchmark}
        result = self.ingestion.ingest(
            list(dict.fromkeys([*symbols, *sorted(benchmarks)])),
            end=trade_date,
            lookback_days=self.config.ingest_lookback_days,
        )
        return {"succeeded": result["succeeded"], "failed": result["failed"]}

    @staticmethod
    def _step(fn) -> dict[str, Any]:
        try:
            return {"ok": True, **fn()}
        except Exception as exc:  # noqa: BLE001 - recorded; the safety check decides whether to go on
            logger.warning("pipeline step failed: %s", exc)
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def _symbol(
        self, symbol: str, agent_id: str, trade_date: str, analysts: list[str] | None
    ) -> dict[str, Any]:
        result: dict[str, Any] = {"symbol": symbol}
        step = "research"
        try:
            run = self.research.analyze(
                symbol,
                trade_date,
                RunOptions(
                    analysts=analysts,
                    agent_id=agent_id,
                    selection=self.config.selection.get(
                        symbol, {"reason": "manual watchlist"}
                    ),
                ),
            )
            result.update(research_run_id=run.id, rating=run.rating)

            step = "proposal planning"
            planned = self.bridge.propose(run.id, agent_id=agent_id)
            proposal_id = planned.get("proposal_id")
            result.update(
                action=planned["action"],
                bridge_reason=planned["reason"],
                proposal_id=proposal_id,
            )
            if proposal_id and planned["action"] != "existing":
                step = "proposal review"
                result["gates"] = self._review(proposal_id)
        except Exception as exc:  # noqa: BLE001 - one symbol must not stop the cycle
            result["error"] = f"{step} failed: {type(exc).__name__}: {exc}"
        return result

    def _review(self, proposal_id: str) -> dict[str, Any]:
        """Run a fresh proposal through every pre-submission gate, stopping at the first refusal."""
        wf = self.workflow
        proposal = wf.risk_review(proposal_id)
        gates: dict[str, Any] = {"risk": proposal.risk.approved}
        if not proposal.risk.approved:
            return {**gates, "stopped_at": "risk", "reasons": proposal.risk.reasons}
        proposal = wf.protection_review(proposal_id)
        gates["protection"] = proposal.protection.approved
        if not proposal.protection.approved:
            return {
                **gates,
                "stopped_at": "protection",
                "reasons": proposal.protection.reasons,
            }
        proposal = asyncio.run(wf.broker_review(proposal_id))
        gates["broker"] = proposal.broker_review.approved
        if not proposal.broker_review.approved:
            return {
                **gates,
                "stopped_at": "broker",
                "reasons": proposal.broker_review.warnings,
            }
        proposal = wf.policy_review(proposal_id)
        gates["policy"] = proposal.execution_policy.approved
        if not proposal.execution_policy.approved:
            from ..trading.automatic import approve

            if approve(wf, proposal):
                return {
                    **gates,
                    "policy": True,
                    "stopped_at": None,
                    "status": "approved_for_execution",
                }
            return {
                **gates,
                "stopped_at": "policy",
                "reasons": proposal.execution_policy.reasons,
            }
        wf.approve_for_execution(proposal_id)
        return {**gates, "stopped_at": None, "status": "approved_for_execution"}
