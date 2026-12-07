"""The dashboard's summary route."""

from __future__ import annotations

from fastapi import APIRouter

from ..ops.dashboard import dashboard_summary as build_summary
from . import wiring

router = APIRouter()


@router.get("/dashboard/summary")
async def dashboard_summary() -> dict:
    return build_summary(wiring.repository)
