"""Research routes: runs, their reports and proposals, outcomes and the entity graph."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel

from ..research.service import list_run_summaries
from . import wiring
from .errors import bad_request

router = APIRouter()


class ResearchRequest(BaseModel):
    symbol: str
    trade_date: str | None = None
    analysts: list[str] | None = None


class ResearchProposeRequest(BaseModel):
    agent_id: str | None = None


@router.post("/research/runs")
async def run_research(request: ResearchRequest):
    """Run the research graph synchronously (minutes with a live model); prefer the
    research.analyze worker task for scheduled use."""
    try:
        return await asyncio.to_thread(
            wiring.research_service.analyze,
            request.symbol,
            request.trade_date,
            request.analysts,
        )
    except ValueError as exc:
        raise bad_request(exc) from exc


@router.get("/research/runs")
async def list_research_runs(
    symbol: str | None = None, limit: int = 50, include_evals: bool = False
):
    """Runs without their evidence text (it can be large); fetch one run for the full text.

    Eval replay runs are left out unless ``include_evals`` is set."""
    return {"runs": list_run_summaries(wiring.repository, symbol, limit, include_evals)}


@router.post("/research/runs/{run_id}/propose")
async def propose_from_research(
    run_id: str, request: ResearchProposeRequest | None = None
):
    try:
        return await asyncio.to_thread(
            wiring.research_bridge.propose,
            run_id,
            request.agent_id if request else None,
        )
    except ValueError as exc:
        raise bad_request(exc) from exc


@router.get("/research/outcomes")
async def list_decision_outcomes(symbol: str | None = None, limit: int = 100):
    return {
        "outcomes": wiring.repository.list_decision_outcomes(symbol=symbol, limit=limit)
    }


@router.get("/research/entity-graph")
async def research_entity_graph(symbol: str | None = None, as_of: str | None = None):
    """The entity graph built from stored documents known by ``as_of`` (YYYY-MM-DD, default today).

    With ``symbol``, also the links the analyst tool shows for it."""
    from ..research.tools.entity_graph import build_entity_graph, render_links

    day = as_of or datetime.now(UTC).date().isoformat()
    try:
        graph = build_entity_graph(wiring.repository, day)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="as_of must be YYYY-MM-DD") from exc
    data = graph.as_dict()
    if symbol:
        data["links"] = render_links(graph, symbol.strip().upper())
    return data


@router.get("/research/runs/{run_id}/report", response_class=PlainTextResponse)
async def research_run_report(run_id: str) -> str:
    """The run as one markdown report (complete_report.md)."""
    from ..research.memory.reporting import render_report

    run = wiring.repository.get_research_run(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="research run not found")
    return render_report(run)


@router.get("/research/runs/{run_id}")
async def get_research_run(run_id: str):
    run = wiring.repository.get_research_run(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="research run not found")
    return run
