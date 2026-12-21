"""Agent credit, the golden set and its evals, and the triage cases and evals."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ..core.models import CaseReview
from . import wiring
from .errors import bad_request

router = APIRouter()


class CreditTierApproval(BaseModel):
    expected_tier: str
    key: str
    approved_by: str


class GoldenMineRequest(BaseModel):
    threshold: float = 0.02
    per_selection: int = 10


class GoldenReviewRequest(BaseModel):
    reviewed_by: str | None = None
    note: str = ""


class EvalRequest(BaseModel):
    parameters: dict[str, Any] | None = None
    change_id: str | None = None
    label: str = ""


class TriageEvalRequest(BaseModel):
    label: str = ""


@router.get("/agents/credit")
async def agent_credit(scope: str = "decisions", as_of: str | None = None) -> dict:
    """Every credit key's record: live and paper decisions, or ``scope=backtest``."""
    from ..research.credit.ledger import CreditQueryError, credit_overview

    try:
        return credit_overview(wiring.repository, scope, as_of)
    except CreditQueryError as exc:
        raise bad_request(exc) from exc


@router.get("/agents/credit/ledger")
async def agent_credit_ledger(key: str, limit: int = 200) -> dict:
    """A credit key's ledger entries, newest first."""
    from ..research.credit.ledger import ledger

    return {
        "key": key,
        "entries": ledger(wiring.repository, key, max(1, min(limit, 2000))),
    }


@router.get("/agents/credit/tiers")
async def agent_credit_tiers() -> dict:
    """The tier in force for each Portfolio Manager key, and any raise awaiting approval."""
    return {
        "tiers": [
            s.model_dump(mode="json") for s in wiring.repository.list_credit_tiers()
        ]
    }


@router.post("/agents/credit/tiers/approve")
async def approve_credit_tier(request: CreditTierApproval) -> dict:
    """Put a key's pending tier raise in force (it raises risk, so a person decides)."""
    from ..research.credit.tiers import approve_raise

    try:
        return approve_raise(
            wiring.repository,
            request.key,
            request.approved_by,
            expected=request.expected_tier,
        ).model_dump(mode="json")
    except ValueError as exc:
        raise bad_request(exc) from exc


@router.post("/research/golden/mine")
async def mine_golden(request: GoldenMineRequest | None = None):
    from ..research.evals.golden import MiningPlan, mine_golden_cases

    request = request or GoldenMineRequest()
    try:
        return mine_golden_cases(
            wiring.repository,
            MiningPlan(
                threshold=request.threshold, per_selection=request.per_selection
            ),
        )
    except ValueError as exc:
        raise bad_request(exc) from exc


@router.get("/research/golden")
async def list_golden_cases(status: str | None = None, limit: int = 500):
    from ..research.evals.golden import case_for_display

    cases = wiring.repository.list_golden_cases(status=status, limit=limit)
    return {"cases": [case_for_display(c) for c in cases]}


@router.get("/research/golden/{case_id}")
async def get_golden_case(case_id: str):
    case = wiring.repository.get_golden_case(case_id)
    if not case:
        raise HTTPException(status_code=404, detail="golden case not found")
    return case


@router.post("/research/golden/{case_id}/approve")
async def approve_golden_case(case_id: str, request: GoldenReviewRequest | None = None):
    return _review_golden(case_id, True, request)


@router.post("/research/golden/{case_id}/reject")
async def reject_golden_case(case_id: str, request: GoldenReviewRequest | None = None):
    return _review_golden(case_id, False, request)


def _review_golden(case_id: str, approve: bool, request: GoldenReviewRequest | None):
    from ..research.evals.golden import case_for_display, review_case

    request = request or GoldenReviewRequest()
    try:
        case = review_case(
            wiring.repository,
            case_id,
            CaseReview(approve=approve, **request.model_dump()),
        )
    except ValueError as exc:
        raise bad_request(exc) from exc
    return case_for_display(case)


@router.post("/research/evals")
async def run_eval(request: EvalRequest):
    """Replay the golden set synchronously (minutes with a live model); prefer the
    research.eval worker task."""
    from ..research.evals.golden_eval import run_golden_eval

    try:
        return await asyncio.to_thread(
            run_golden_eval,
            wiring.research_service,
            parameters=request.parameters,
            change_id=request.change_id,
            label=request.label,
        )
    except ValueError as exc:
        raise bad_request(exc) from exc


@router.get("/research/evals")
async def list_evals(limit: int = 50, suite: str = "research"):
    """Eval runs of a suite (research or triage) without their per-case rows."""
    runs = [
        r for r in wiring.repository.list_eval_runs(limit=10_000) if r.suite == suite
    ]
    return {
        "evals": [
            run.model_dump(mode="json", exclude={"cases"}) for run in runs[:limit]
        ]
    }


@router.get("/research/evals/compare")
async def compare_evals_route(base: str, candidate: str):
    from ..research.evals.golden_eval import compare_evals

    left = wiring.repository.get_eval_run(base)
    right = wiring.repository.get_eval_run(candidate)
    if not left or not right:
        raise HTTPException(status_code=404, detail="eval run not found")
    return compare_evals(left, right)


@router.get("/research/evals/{eval_id}")
async def get_eval(eval_id: str):
    record = wiring.repository.get_eval_run(eval_id)
    if not record:
        raise HTTPException(status_code=404, detail="eval run not found")
    return record


@router.get("/strategy-parameters/changes/{change_id}/eval")
async def parameter_change_eval(change_id: str):
    """The change's golden-set eval next to the active snapshot's."""
    from ..research.evals.golden_eval import approval_view

    change = wiring.repository.get_parameter_change(change_id)
    if not change:
        raise HTTPException(status_code=404, detail="parameter change not found")
    return approval_view(wiring.repository, change)


@router.get("/triage/cases")
async def list_triage_cases(status: str | None = None, limit: int = 500):
    return {
        "cases": [
            c.model_dump(mode="json", exclude={"evidence"})
            for c in wiring.repository.list_triage_cases(status=status, limit=limit)
        ]
    }


@router.post("/triage/cases/{case_id}/approve")
async def approve_triage_case(case_id: str, request: GoldenReviewRequest | None = None):
    return _review_triage(case_id, True, request)


@router.post("/triage/cases/{case_id}/reject")
async def reject_triage_case(case_id: str, request: GoldenReviewRequest | None = None):
    return _review_triage(case_id, False, request)


def _review_triage(case_id: str, approve: bool, request: GoldenReviewRequest | None):
    from ..assistants.triage.evals import review_triage_case

    request = request or GoldenReviewRequest()
    try:
        case = review_triage_case(
            wiring.repository,
            case_id,
            CaseReview(approve=approve, **request.model_dump()),
        )
    except ValueError as exc:
        raise bad_request(exc) from exc
    return case.model_dump(mode="json", exclude={"evidence"})


@router.post("/triage/evals")
async def run_triage_eval_route(request: TriageEvalRequest | None = None):
    """Replay the approved triage cases now; prefer the triage.eval worker task."""
    from ..assistants.triage.evals import run_triage_eval

    try:
        return await asyncio.to_thread(
            run_triage_eval, wiring.triage_agent(), request.label if request else ""
        )
    except ValueError as exc:
        raise bad_request(exc) from exc
