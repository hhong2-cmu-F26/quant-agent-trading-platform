"""Broker and portfolio routes: syncs, approvals, exits, quotes, account and positions."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ..assistants.triage.incidents import IncidentService
from ..core.models import AccountState
from ..trading.live_safety import LiveSafetyConfig, LiveSafetyService
from . import wiring
from .errors import bad_request

router = APIRouter()


class SymbolsRequest(BaseModel):
    symbols: list[str]


class LiveSafetyRequest(BaseModel):
    max_pending_tasks: int = 100
    max_running_tasks: int = 10
    max_market_data_age_seconds: int = 86_400
    max_submitted_order_age_seconds: int = 3_600


@router.get("/broker/capabilities")
async def broker_capabilities():
    broker = wiring.order_workflow.broker
    return {"broker": broker.broker_name, **broker.capabilities.describe()}


@router.post("/broker/sync-portfolio")
async def sync_portfolio():
    return await wiring.portfolio_sync_service.sync()


@router.post("/broker/sync-orders")
async def sync_broker_orders(limit: int = 50):
    return await wiring.broker_order_sync_service.sync_submitted(limit=limit)


@router.get("/broker/approvals")
async def broker_approvals():
    """Orders waiting for the customer's approval in the broker's app, and whether approvals are on."""
    return await wiring.oversight().approvals()


@router.post("/broker/approvals/{approval_id}/decline")
async def decline_broker_approval(approval_id: str):
    try:
        return await wiring.oversight().decline(approval_id)
    except NotImplementedError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/broker/approvals/decline-stale")
async def decline_stale_broker_approvals():
    return await wiring.oversight().decline_stale()


@router.get("/broker/agent-orders/unknown")
async def unknown_agent_orders():
    unknown = await wiring.oversight().unknown_agent_orders()
    return {"supported": unknown is not None, "unknown": unknown or []}


@router.get("/broker/exits")
async def broker_exits(limit: int = 200):
    """Broker-held exits (OCO take-profit + stop-loss) recorded on filled proposals."""
    return {
        "exits": [
            {
                "proposal_id": p.id,
                "strategy_id": p.strategy_id,
                **p.protective_order.model_dump(mode="json", exclude={"raw"}),
            }
            for p in wiring.repository.list_proposals(limit=limit)
            if p.protective_order
        ]
    }


@router.post("/broker/exits/place")
async def place_broker_exits():
    return await wiring.order_workflow.protective.protect_filled()


@router.post("/broker/exits/sync")
async def sync_broker_exits():
    return await wiring.order_workflow.protective.sync()


@router.get("/broker/realized-results")
async def broker_realized_results(
    days: int = 90, span: str = "3month", refresh: bool = False
):
    """Realized profit and loss at the broker, by strategy. ``refresh`` asks the broker again."""
    from datetime import date, timedelta

    from ..broker.results import RealizedResultsService

    service = RealizedResultsService(wiring.repository, wiring.order_workflow.broker)
    if not refresh:
        latest = service.latest()
        if latest:
            return latest
    end = date.today()
    return await service.collect(end - timedelta(days=days), end, span=span)


@router.post("/live/safety-check")
async def live_safety_check(request: LiveSafetyRequest | None = None):
    config = LiveSafetyConfig(**(request.model_dump() if request else {}))
    service = LiveSafetyService(wiring.repository, wiring.order_workflow.broker, config)
    report = await service.check()
    # Errors open (or refresh) triage incidents; repeats while open share one.
    IncidentService(wiring.repository).record_safety(report)
    return report


@router.get("/portfolio/positions")
async def list_positions() -> dict:
    return {"positions": wiring.repository.list_positions()}


@router.get("/account")
async def get_account() -> dict:
    return {"account": wiring.repository.get_account_state()}


@router.put("/account")
async def update_account(account: AccountState):
    return wiring.repository.save_account_state(account)


@router.get("/broker/orders")
async def list_broker_orders(limit: int = 50) -> dict:
    return {"broker_orders": wiring.repository.list_broker_orders(limit=limit)}


@router.post("/broker/quotes")
async def get_equity_quotes(request: SymbolsRequest):
    try:
        return {
            "quotes": await wiring.order_workflow.broker.get_equity_quotes(
                request.symbols
            )
        }
    except ValueError as exc:
        raise bad_request(exc) from exc


@router.post("/broker/tradability")
async def get_equity_tradability(request: SymbolsRequest):
    try:
        return {
            "tradability": await wiring.order_workflow.broker.get_equity_tradability(
                request.symbols
            )
        }
    except ValueError as exc:
        raise bad_request(exc) from exc
