"""Operations routes: health, the worker, daily reviews, observations, incidents,
the audit log and the live-run checks."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from ..broker.halt import HaltGuard
from ..assistants.triage.incidents import IncidentService
from ..core.models import DailyReviewReport, ObservationRecord, ObservationStatus
from ..ops import automation
from ..core.models import AutomationLevel
from ..strategies import registry as controls
from typing import Literal
from ..ops.liveness import worker_status
from . import wiring
from .errors import bad_request, day_param

router = APIRouter()


class HaltRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=500, pattern=r"\S")
    broker_only: bool = False


class ResumeRequest(HaltRequest):
    version: str = Field(min_length=1, max_length=128)


def _operator(request: Request):
    if not getattr(request.state, "token_verified", False):
        raise HTTPException(403, "configure and supply the API token")
    return "api:" + (request.client.host if request.client else "operator")


@router.get("/strategies/registry")
def strategy_registry():
    return controls.describe(wiring.order_workflow)


@router.post("/strategies/registry/{sid}/mode")
def change_strategy(sid: str, request: Request, body: controls.Change):
    if (
        body.mode == "live"
        and not body.backtest_id
        and getattr(
            controls.registry(wiring.order_workflow.store).entries.get(sid),
            "mode",
            None,
        )
        != "live"
    ):
        raise HTTPException(422, "live promotion requires backtest_id")
    try:
        return controls.request_change(
            wiring.order_workflow, sid, body, _operator(request)
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


class Approval(BaseModel):
    approved_by: str = Field(min_length=1, max_length=128, pattern=r"\S")


@router.post("/strategies/registry/changes/{change_id}/approve")
def approve_strategy(change_id: str, request: Request, body: Approval):
    try:
        return controls.approve(
            wiring.order_workflow,
            change_id,
            _operator(request) + "/" + body.approved_by,
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


class Assignment(BaseModel):
    acquisition_price: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    version: int
    quantities: dict[str, float]


@router.post("/strategies/sleeves/{symbol}")
def assign_position(symbol: str, body: Assignment, request: Request):
    from ..strategies.sleeves import assign

    actor = _operator(request)
    wf = wiring.order_workflow
    try:
        with wf.mandate.reservation_lock():
            return {
                "version": assign(
                    wf.store,
                    symbol.strip().upper(),
                    body.quantities,
                    body.version,
                    actor,
                    acquisition_price=body.acquisition_price,
                )
            }
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


class LevelRequest(BaseModel):
    level: AutomationLevel
    approved_by: str | None = Field(default=None, max_length=128, pattern=r"\S")
    reason: str = Field(default="operator", max_length=500, pattern=r"\S")


@router.get("/discovery/lists/{day}")
def discovery_list(day: str):
    from datetime import date

    try:
        wanted = None if day == "latest" else date.fromisoformat(day)
    except ValueError as exc:
        raise HTTPException(422, "Expected YYYY-MM-DD or latest") from exc
    report = next(
        (
            r
            for r in wiring.repository.loop_reports("discovery")
            if not wanted or r.day == wanted
        ),
        None,
    )
    if not report and wanted:
        raise HTTPException(404, "No candidate list for this day")
    return report


@router.get("/reports/retrospective")
def retrospective():
    return next(iter(wiring.repository.loop_reports("retro")), None)


@router.get("/automation")
def automation_status():
    return automation.current(wiring.repository)


@router.get("/automation/overview")
def automation_overview():
    from ..ops.loop import overview

    return overview(wiring.order_workflow)


@router.get("/automation/breakers")
def automation_breakers():
    return {
        "active": automation.active(wiring.order_workflow),
        "last_transition": automation_status().breakers,
    }


@router.post("/automation/level")
async def set_level(request: Request, body: LevelRequest):
    actor = _operator(request)
    workflow = wiring.order_workflow
    observed = automation.current(workflow.store)
    if body.level == "auto" and observed.level != "auto":
        if not body.approved_by or workflow.broker.broker_name not in {"mock", "paper"}:
            raise HTTPException(409, "auto requires approved_by and a simulated broker")
        if not await automation.sample(workflow):
            raise HTTPException(409, "account equity unavailable")
    try:
        return automation.change(workflow, body, actor, observed)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/live/halt")
def halt_status():
    return HaltGuard(wiring.repository).status()


@router.post("/live/halt")
def halt(request: Request, body: HaltRequest):
    return HaltGuard(wiring.repository).halt(
        _operator(request), body.reason, body.broker_only
    )


@router.post("/live/resume")
def resume(request: Request, body: ResumeRequest):
    try:
        return HaltGuard(wiring.repository).resume(
            _operator(request), body.reason, body.version, scoped=body.broker_only
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


class ObservationUpdateRequest(BaseModel):
    follow_up: dict = Field(default_factory=dict)
    status: ObservationStatus | None = None


class DailyReviewRequest(BaseModel):
    report_date: str | None = None
    notes: str = ""


class IncidentRequest(BaseModel):
    title: str
    description: str = ""
    diagnose: bool = True


class IncidentResolveRequest(BaseModel):
    category: str
    cause: str = ""
    resolved_by: str | None = None


@router.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@router.get("/worker/liveness")
def worker_liveness():
    return worker_status(wiring.repository)


@router.post("/worker/run-once")
async def run_worker_once(limit: int = 10):
    # Handlers call asyncio.run() for broker I/O, which cannot run on the API's
    # event loop; a worker thread gets its own.
    summary = await asyncio.to_thread(wiring.task_worker.run_once, limit)
    return {
        "processed": summary.processed,
        "succeeded": summary.succeeded,
        "failed": summary.failed,
    }


@router.get("/audit")
async def audit_log() -> dict:
    return {"events": wiring.repository.list_audit_events()}


@router.post("/reports/daily", response_model=DailyReviewReport)
async def generate_daily_report(
    request: DailyReviewRequest | None = None,
) -> DailyReviewReport:
    from datetime import date

    try:
        report_date = (
            date.fromisoformat(request.report_date)
            if request and request.report_date
            else None
        )
    except ValueError as exc:
        raise bad_request(ValueError("report_date must use YYYY-MM-DD format")) from exc
    return wiring.daily_review_service.generate(
        report_date=report_date, notes=request.notes if request else ""
    )


@router.get("/reports/daily")
async def list_daily_reports(limit: int = 50) -> dict:
    return {"reports": wiring.daily_review_service.list(limit=limit)}


@router.get("/reports/daily/{report_id}")
async def get_daily_report(report_id: str):
    report = wiring.daily_review_service.get(report_id)
    if not report:
        raise HTTPException(status_code=404, detail="daily report not found")
    return report


@router.post("/observations", response_model=ObservationRecord)
async def record_observation(record: ObservationRecord) -> ObservationRecord:
    return wiring.observation_service.record(record)


@router.get("/observations")
async def list_observations(
    status: str | None = None, symbol: str | None = None, limit: int = 50
) -> dict:
    return {
        "observations": wiring.observation_service.list(
            status=status, symbol=symbol, limit=limit
        )
    }


@router.get("/observations/{observation_id}")
async def get_observation(observation_id: str):
    record = wiring.repository.get_observation(observation_id)
    if not record:
        raise HTTPException(status_code=404, detail="observation not found")
    return record


@router.patch("/observations/{observation_id}", response_model=ObservationRecord)
async def update_observation(
    observation_id: str, request: ObservationUpdateRequest
) -> ObservationRecord:
    try:
        return wiring.observation_service.update_follow_up(
            observation_id, request.follow_up, status=request.status
        )
    except ValueError as exc:
        raise bad_request(exc) from exc


@router.get("/live/drill")
async def live_drill(since: str | None = None):
    """The dry-run drill judged day by day against docs/dry-run-drill.md (Phase L)."""
    from ..ops.drill import judge_days

    return judge_days(wiring.repository, day_param(since, "since"))


def _start_of(since: str | None) -> datetime | None:
    day = day_param(since, "since")
    return datetime.combine(day, datetime.min.time(), tzinfo=UTC) if day else None


@router.get("/live/replies")
async def live_replies(since: str | None = None):
    """The live broker replies recorded so far, checked against what the parser expects."""
    from ..broker.mcp.reply_check import report

    return report(wiring.repository, _start_of(since))


@router.get("/live/model-checks")
async def live_model_checks(since: str | None = None):
    """Evidence-gate and tool-round figures from live-model runs (Phase L)."""
    from ..ops.live_model import report

    return report(wiring.repository, _start_of(since))


@router.get("/incidents")
async def list_incidents(status: str | None = None, limit: int = 50):
    """Incidents without their evidence text; fetch one for the full diagnosis."""
    return {
        "incidents": [
            i.model_dump(mode="json", exclude={"evidence"})
            for i in wiring.repository.list_incidents(status=status, limit=limit)
        ]
    }


@router.post("/incidents")
async def open_incident(request: IncidentRequest):
    """Ask the triage agent about something that looks wrong; diagnoses it now by default."""
    try:
        incident = IncidentService(wiring.repository).on_demand(
            request.title, request.description
        )
    except ValueError as exc:
        raise bad_request(exc) from exc
    if request.diagnose:
        incident = await asyncio.to_thread(wiring.triage_agent().diagnose, incident.id)
    return incident


@router.post("/incidents/scan")
async def scan_incidents():
    opened = IncidentService(wiring.repository).scan()
    return {"opened": [i.id for i in opened]}


@router.get("/incidents/{incident_id}")
async def get_incident(incident_id: str):
    incident = wiring.repository.get_incident(incident_id)
    if not incident:
        raise HTTPException(status_code=404, detail="incident not found")
    return incident


@router.post("/incidents/{incident_id}/diagnose")
async def diagnose_incident(incident_id: str):
    try:
        return await asyncio.to_thread(wiring.triage_agent().diagnose, incident_id)
    except ValueError as exc:
        raise bad_request(exc) from exc


@router.post("/incidents/{incident_id}/resolve")
async def resolve_incident(incident_id: str, request: IncidentResolveRequest):
    try:
        return IncidentService(wiring.repository).resolve(
            incident_id, request.category, request.cause, request.resolved_by
        )
    except ValueError as exc:
        raise bad_request(exc) from exc
