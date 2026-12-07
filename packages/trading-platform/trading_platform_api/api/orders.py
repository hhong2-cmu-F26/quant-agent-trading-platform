"""Order proposal routes: create, review, approve, submit, cancel, protect, reconcile."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ..core.models import BrokerOrderSnapshot, OrderProposalCreate
from . import wiring
from .errors import bad_request

router = APIRouter()


class ExecutionApprovalRequest(BaseModel):
    approved_by: str | None = Field(default=None, max_length=100)


@router.post("/orders/proposals/{proposal_id}/protect")
async def protect_proposal(proposal_id: str):
    proposal = wiring.repository.get_proposal(proposal_id)
    if not proposal:
        raise HTTPException(status_code=404, detail="proposal not found")
    protective = wiring.order_workflow.protective
    if not protective.needs_exit(proposal):
        raise HTTPException(
            status_code=400,
            detail="only a filled buy with a protection plan and no exit yet",
        )
    return await protective.protect(proposal)


@router.post("/orders/proposals")
async def create_order_proposal(request: OrderProposalCreate):
    try:
        return wiring.order_workflow.create_proposal(request)
    except ValueError as exc:
        raise bad_request(exc) from exc


@router.get("/orders/proposals")
async def list_order_proposals(status: str | None = None, limit: int = 50) -> dict:
    return {"proposals": wiring.repository.list_proposals(status=status, limit=limit)}


@router.get("/orders/proposals/{proposal_id}")
async def get_order_proposal(proposal_id: str):
    proposal = wiring.repository.get_proposal(proposal_id)
    if not proposal:
        raise HTTPException(status_code=404, detail="proposal not found")
    return proposal


@router.post("/orders/proposals/{proposal_id}/risk-review")
async def risk_review(proposal_id: str):
    try:
        return wiring.order_workflow.risk_review(proposal_id)
    except ValueError as exc:
        raise bad_request(exc) from exc


@router.post("/orders/proposals/{proposal_id}/protection-review")
async def protection_review(proposal_id: str):
    try:
        return wiring.order_workflow.protection_review(proposal_id)
    except ValueError as exc:
        raise bad_request(exc) from exc


@router.post("/orders/proposals/{proposal_id}/broker-review")
async def broker_review(proposal_id: str):
    try:
        return await wiring.order_workflow.broker_review(proposal_id)
    except ValueError as exc:
        raise bad_request(exc) from exc


@router.post("/orders/proposals/{proposal_id}/approve")
async def approve(proposal_id: str, request: ExecutionApprovalRequest | None = None):
    """A person's approval, so it doesn't need TRADING_PLATFORM_ALLOW_AUTO_SUBMIT."""
    approved_by = (
        (request.approved_by if request else None) or ""
    ).strip() or "operator"
    try:
        return wiring.order_workflow.approve_for_execution(
            proposal_id, approved_by=approved_by
        )
    except ValueError as exc:
        raise bad_request(exc) from exc


@router.post("/orders/proposals/{proposal_id}/policy-review")
async def policy_review(proposal_id: str):
    try:
        return wiring.order_workflow.policy_review(proposal_id)
    except ValueError as exc:
        raise bad_request(exc) from exc


@router.post("/orders/proposals/{proposal_id}/submit")
async def submit(proposal_id: str):
    try:
        return await wiring.order_workflow.submit(proposal_id)
    except ValueError as exc:
        raise bad_request(exc) from exc


@router.post("/orders/proposals/{proposal_id}/cancel")
async def cancel_order(proposal_id: str):
    try:
        return await wiring.order_workflow.cancel(proposal_id)
    except ValueError as exc:
        raise bad_request(exc) from exc


@router.post("/orders/reconcile")
async def reconcile_order(snapshot: BrokerOrderSnapshot):
    try:
        return wiring.reconciliation_service.reconcile_order(snapshot)
    except ValueError as exc:
        raise bad_request(exc) from exc
