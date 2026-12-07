"""Desk routes: questions answered from stored records with checked citations."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from . import wiring
from .errors import bad_request

router = APIRouter()


class DeskQuestionRequest(BaseModel):
    question: str
    asked_by: str | None = None


@router.post("/desk/questions")
async def ask_desk(request: DeskQuestionRequest):
    """Ask the desk a question; it answers from stored records with checked citations."""
    try:
        return await asyncio.to_thread(
            wiring.desk_agent().ask, request.question, request.asked_by
        )
    except ValueError as exc:
        raise bad_request(exc) from exc


@router.get("/desk/questions")
async def list_desk_questions(limit: int = 50):
    """Questions and answers, newest first, without their evidence text."""
    return {
        "questions": [
            q.model_dump(mode="json", exclude={"evidence"})
            for q in wiring.repository.list_desk_questions(limit=limit)
        ]
    }


@router.get("/desk/questions/{question_id}")
async def get_desk_question(question_id: str):
    question = wiring.repository.get_desk_question(question_id)
    if not question:
        raise HTTPException(status_code=404, detail="desk question not found")
    return question
