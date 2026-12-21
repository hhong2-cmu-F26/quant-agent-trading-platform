from __future__ import annotations
from ..strategies.outcomes import breakdown

from .automation import current, NY
from .loop import day_summary
from ..core.models import utc_now

import os
from collections import Counter
from datetime import date
from typing import Any

from ..broker.halt import HaltGuard
from .liveness import worker_status
from ..broker.results import realized_on
from ..core.models import BrokerOrderStatus, DailyReviewReport, ObservationStatus
from ..research.bridge.plan import STRATEGY_ID as RESEARCH_STRATEGY_ID
from ..research.llm.budget import tokens_spent_today
from ..core.store import Repository


class DailyReviewService:
    """Generate durable operator review snapshots from local trading state."""

    def __init__(self, store: Repository):
        self.store = store

    def generate(
        self, report_date: date | None = None, notes: str = ""
    ) -> DailyReviewReport:
        account = self.store.get_account_state()
        positions = self.store.list_positions()
        proposals = self.store.list_proposals(limit=10_000)
        broker_orders = self.store.list_broker_orders(limit=10_000)
        backtests = self.store.list_backtests(limit=10_000)
        observations = self.store.list_observations(limit=10_000)
        pending_tasks = self.store.list_tasks(status="pending", limit=10_000)
        running_tasks = self.store.list_tasks(status="running", limit=10_000)
        failed_tasks = self._failed_tasks(limit=10_000)

        position_exposure = sum(
            abs(position.quantity * position.average_price) for position in positions
        )
        status_counts = Counter(
            str(
                proposal.status.value
                if hasattr(proposal.status, "value")
                else proposal.status
            )
            for proposal in proposals
        )
        broker_status_counts = Counter(
            str(order.status.value if hasattr(order.status, "value") else order.status)
            for order in broker_orders
        )
        filled_orders = [
            order for order in broker_orders if order.status == BrokerOrderStatus.FILLED
        ]
        open_observations = [
            record
            for record in observations
            if record.status == ObservationStatus.OBSERVING
        ]

        from .risk_context import context

        report_day = report_date or utc_now().astimezone(NY).date()
        halt = HaltGuard(self.store).status()
        worker = worker_status(self.store)
        report = DailyReviewReport(
            report_date=report_day,
            account_summary={
                "buying_power": account.buying_power if account else None,
                "cash": account.cash if account else None,
                "equity": account.equity if account else None,
                "position_count": len(
                    [
                        position
                        for position in positions
                        if abs(position.quantity) > 1e-12
                    ]
                ),
                "gross_position_exposure": round(position_exposure, 2),
            },
            trade_summary={
                "proposal_count": len(proposals),
                "proposal_status_counts": dict(status_counts),
                "broker_order_count": len(broker_orders),
                "broker_status_counts": dict(broker_status_counts),
                "filled_order_count": len(filled_orders),
                "submitted_notional": round(
                    sum(
                        order.submitted_quantity * (order.average_fill_price or 0.0)
                        for order in broker_orders
                    ),
                    2,
                ),
                "realized_pnl": realized_on(self.store, report_day),
                "costs": self._costs(report_day),
            },
            risk_summary={
                "context": context(self.store, positions, account, report_day),
                "loop": day_summary(self.store, report_day),
                "automation": current(self.store).model_dump(mode="json"),
                "trading_halt": halt,
                "worker_liveness": worker,
                "pending_task_count": len(pending_tasks),
                "running_task_count": len(running_tasks),
                "failed_task_count": len(failed_tasks),
                "risk_rejected_count": status_counts.get("risk_rejected", 0),
                "failed_order_count": status_counts.get("failed", 0)
                + broker_status_counts.get("failed", 0),
                "cancelled_order_count": status_counts.get("cancelled", 0)
                + broker_status_counts.get("cancelled", 0),
            },
            performance_summary={
                **self._performance_summary(backtests),
                "agent_credit": self._credit(report_day),
                "by_market": breakdown(self.store, report_day, proposals, observations),
            },
            anomalies=[
                *(
                    ["Trading halted: " + ", ".join(halt["flags"])]
                    if halt["halted"]
                    else []
                ),
                *(
                    [f"Worker {worker['state']}: cycles blocked pending reconciliation"]
                    if worker["cycles_blocked"]
                    else []
                ),
                *(["account state has not been synced"] if account is None else []),
                *_task_anomalies(pending_tasks, running_tasks, failed_tasks),
                *_order_anomalies(proposals, broker_orders),
            ],
            next_observation_focus=[
                {
                    "id": record.id,
                    "symbol": record.symbol,
                    "strategy_id": record.strategy_id,
                    "trigger_kind": record.trigger_kind,
                    "risk_level": record.risk_level,
                }
                for record in open_observations[:5]
            ],
            notes=notes,
        )
        saved = self.store.save_daily_report(report)
        self.store.audit(
            "daily_review_generated",
            report_id=saved.id,
            report_date=saved.report_date.isoformat(),
        )
        return saved

    def list(self, limit: int = 50) -> list[DailyReviewReport]:
        return self.store.list_daily_reports(limit=limit)

    def get(self, report_id: str) -> DailyReviewReport | None:
        return self.store.get_daily_report(report_id)

    def _costs(self, day: date) -> dict[str, Any]:
        """The day's LLM spend: tokens from research runs and settlements, priced if a rate is set.

        ``TRADING_PLATFORM_LLM_USD_PER_MILLION_TOKENS`` is a blended rate; without it the
        cost stays None. Equity orders at the broker are commission-free, so no fees.
        """
        day_iso = day.isoformat()
        tokens = tokens_spent_today(self.store, day_iso)
        runs = [
            run
            for run in self.store.list_research_runs(limit=10_000)
            if run.created_at.strftime("%Y-%m-%d") == day_iso
        ]
        rate = os.getenv("TRADING_PLATFORM_LLM_USD_PER_MILLION_TOKENS", "").strip()
        return {
            "llm_tokens": tokens,
            "research_runs": len(runs),
            "llm_cost_usd": round(tokens / 1_000_000 * float(rate), 4)
            if rate
            else None,
            "broker_fees": 0.0,
        }

    def _credit(self, day: date) -> dict[str, Any]:
        from ..research.credit.ledger import credit_summary

        try:
            return credit_summary(self.store, day)
        except Exception as exc:  # noqa: BLE001 - the review still goes out
            return {"error": f"{type(exc).__name__}: {exc}"}

    def _failed_tasks(self, limit: int) -> list[Any]:
        return self.store.list_tasks(status="failed", limit=limit)

    def _performance_summary(self, backtests: list[Any]) -> dict[str, Any]:
        portfolios = [
            record for record in backtests if record.strategy_id != RESEARCH_STRATEGY_ID
        ]
        if not portfolios:
            return {
                "backtest_count": len(backtests),
                "best_return_pct": None,
                "worst_drawdown_pct": None,
                "average_return_pct": None,
                "trade_count": 0,
            }

        returns = [
            float(record.metrics.get("return_pct", 0.0)) for record in portfolios
        ]
        drawdowns = [
            float(record.metrics.get("max_drawdown_pct", 0.0)) for record in portfolios
        ]
        trade_count = sum(
            int(record.metrics.get("trade_count", 0)) for record in portfolios
        )
        return {
            "backtest_count": len(backtests),
            "best_return_pct": round(max(returns), 4),
            "worst_drawdown_pct": round(min(drawdowns), 4),
            "average_return_pct": round(sum(returns) / len(returns), 4),
            "trade_count": trade_count,
        }


def _task_anomalies(
    pending_tasks: list[Any], running_tasks: list[Any], failed_tasks: list[Any]
) -> list[str]:
    anomalies: list[str] = []
    if len(pending_tasks) > 50:
        anomalies.append("pending task backlog exceeds 50")
    if running_tasks:
        anomalies.append("worker tasks are still running")
    if failed_tasks:
        anomalies.append("failed worker tasks require review")
    return anomalies


def _order_anomalies(proposals: list[Any], broker_orders: list[Any]) -> list[str]:
    anomalies: list[str] = []
    if any(
        str(
            proposal.status.value
            if hasattr(proposal.status, "value")
            else proposal.status
        )
        == "failed"
        for proposal in proposals
    ):
        anomalies.append("failed order proposals require review")
    if any(
        order.status in {BrokerOrderStatus.FAILED, BrokerOrderStatus.REJECTED}
        for order in broker_orders
    ):
        anomalies.append("broker rejected or failed orders require reconciliation")
    return anomalies
