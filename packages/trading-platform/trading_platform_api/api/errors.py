"""Small helpers the routers share for turning bad input into HTTP errors."""

from __future__ import annotations

from datetime import date

from fastapi import HTTPException


def bad_request(exc: ValueError) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


def day_param(value: str | None, name: str) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail=f"{name} must be YYYY-MM-DD"
        ) from exc
