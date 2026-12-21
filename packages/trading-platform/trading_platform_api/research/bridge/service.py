"""Apply the bridge to a stored research run and create the order proposal it plans."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

from ...data.date_window import is_historical
from ...core.models import is_backtest_run, is_eval_run
from ...trading.orders import OrderWorkflow
from .plan import BridgeConfig, BridgePlan, OrderContext, plan_order
from ..credit.ledger import CreditConfig
from ..credit.tiers import sizing_for
from ..parameters import active_research_parameters, apply_bridge


class ResearchBridgeService:
    def __init__(self, workflow: OrderWorkflow, config: BridgeConfig | None = None):
        self.workflow = workflow
        self.store = workflow.store
        self.config = config or BridgeConfig()

    def reference_price(self, symbol: str, trade_date: str) -> tuple[float | None, str]:
        """Price to size against: a live broker quote for today's runs, else the stored close."""
        if not is_historical(trade_date):
            try:
                quotes = asyncio.run(self.workflow.broker.get_equity_quotes([symbol]))
            except Exception:  # noqa: BLE001 - fall back to stored bars
                quotes = []
            for quote in quotes:
                for value, source in (
                    (quote.last_trade_price, "broker_last"),
                    (quote.ask_price, "broker_ask"),
                    (quote.bid_price, "broker_bid"),
                ):
                    if value and value > 0:
                        return float(value), source
        cutoff = datetime.strptime(trade_date, "%Y-%m-%d").replace(
            tzinfo=UTC
        ) + timedelta(days=1, microseconds=-1)
        bars = self.store.list_price_bars(symbol, limit=1, as_of=cutoff)
        if bars:
            return bars[
                -1
            ].close, f"stored_close_{bars[-1].timestamp.date().isoformat()}"
        return None, "none"

    def _collect(self, plan, run, collect):
        if plan.request:
            from ...strategies.registry import registry
            from ...strategies.batch import Intent, observe

            spec = registry(self.store).entries[self.config.strategy_id]
            intent = Intent(spec, plan.request, run.id, plan.reason)
            if spec.mode == "off":
                return {"action": "skip", "reason": "strategy off"}
            if collect is not None:
                collect.append(intent)
                return {"action": plan.action.value, "reason": plan.reason}
            if spec.mode == "shadow":
                observe(self.store, intent, run.trade_date)
                return {"action": "shadow", "reason": plan.reason}
        return None

    def propose(
        self, research_run_id: str, agent_id: str | None = None, *, collect=None
    ) -> dict[str, Any]:
        run = self.store.get_research_run(research_run_id)
        if run is None:
            raise ValueError("research run not found")
        if is_eval_run(run):
            raise ValueError("an eval replay run can't be proposed as an order")
        if is_backtest_run(run):
            raise ValueError("a backtest run can't be proposed as an order")
        if run.proposal_id:
            return {
                "research_run_id": run.id,
                "proposal_id": run.proposal_id,
                "action": "existing",
                "reason": "proposal already created for this run",
            }
        agent_id = agent_id or run.agent_id
        if not agent_id:
            raise ValueError("agent_id is required (the run has none)")

        price, price_source = self.reference_price(run.symbol, run.trade_date)
        from ...strategies.sleeves import book

        position = book(self.store).position(self.config.strategy_id, run.symbol)
        account = self.store.get_account_state()
        params, snapshot_id = active_research_parameters(self.store)
        sizing = sizing_for(self.store, run, CreditConfig.from_params(params))
        plan: BridgePlan = plan_order(
            run,
            OrderContext(
                agent_id=agent_id,
                reference_price=price,
                position_quantity=position.quantity if position else 0.0,
                buying_power=account.buying_power if account else None,
            ),
            config=apply_bridge(self.config, params),
            sizing=sizing,
        )
        if early := self._collect(plan, run, collect):
            return early
        proposal_id, recorded = self.workflow.record_research_plan(
            run.id, plan.request, plan.reason
        )
        if not recorded:
            return {
                "research_run_id": run.id,
                "proposal_id": proposal_id,
                "action": "existing",
                "reason": "proposal already created for this run",
            }
        self.store.audit(
            "research_bridge_planned",
            research_run_id=run.id,
            symbol=run.symbol,
            rating=plan.rating,
            action=plan.action.value,
            reason=plan.reason,
            proposal_id=proposal_id,
            reference_price=price,
            price_source=price_source,
            notes=plan.notes,
            parameter_snapshot_id=snapshot_id,
            credit_tier=sizing["tier"] if sizing else None,
            credit_key=sizing["key"] if sizing else None,
        )
        if sizing and sizing["tier"] == "probation" and plan.request is None:
            self.store.audit(
                "credit_shadow_run",
                research_run_id=run.id,
                key=sizing["key"],
                rating=plan.rating,
            )
        return {
            "research_run_id": run.id,
            "proposal_id": proposal_id,
            "action": plan.action.value,
            "reason": plan.reason,
            "rating": plan.rating,
            "reference_price": price,
            "price_source": price_source,
            "notes": plan.notes,
            "parameter_snapshot_id": snapshot_id,
            "credit_tier": sizing["tier"] if sizing else None,
        }
