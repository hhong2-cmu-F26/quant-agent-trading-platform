"""Agent registry routes: agents, their tasks and messages, and heartbeats."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from ..core.models import Agent, AgentMessage, AgentTask
from . import wiring
from .errors import bad_request

router = APIRouter()


@router.post("/agents", response_model=Agent)
async def register_agent(agent: Agent) -> Agent:
    try:
        return wiring.agent_os.register_agent(agent)
    except ValueError as exc:
        raise bad_request(exc) from exc


@router.get("/agents")
async def list_agents() -> dict:
    return {"agents": wiring.repository.list_agents()}


@router.post("/agents/tasks", response_model=AgentTask)
async def create_task(task: AgentTask) -> AgentTask:
    try:
        return wiring.agent_os.create_task(task)
    except ValueError as exc:
        raise bad_request(exc) from exc


@router.get("/agents/tasks")
async def list_tasks(status: str | None = None, limit: int = 50) -> dict:
    return {"tasks": wiring.repository.list_tasks(status=status, limit=limit)}


@router.get("/agents/tasks/{task_id}")
async def get_task(task_id: str):
    task = wiring.repository.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="task not found")
    return task


@router.post("/agents/messages", response_model=AgentMessage)
async def send_message(message: AgentMessage) -> AgentMessage:
    try:
        return wiring.agent_os.send_message(message)
    except ValueError as exc:
        raise bad_request(exc) from exc


@router.get("/agents/messages")
async def list_messages(unread_only: bool = False, limit: int = 50) -> dict:
    return {
        "messages": wiring.repository.list_messages(
            unread_only=unread_only, limit=limit
        )
    }


@router.post("/agents/{agent_id}/heartbeat")
async def heartbeat(agent_id: str) -> dict:
    try:
        return wiring.agent_os.heartbeat(agent_id)
    except ValueError as exc:
        raise bad_request(exc) from exc


# Declared after the literal /agents/tasks and /agents/messages routes, and included
# after the credit router's /agents/credit routes, which it would otherwise capture as
# agent ids.
@router.get("/agents/{agent_id}")
async def get_agent(agent_id: str):
    agent = wiring.repository.get_agent(agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="agent not found")
    return agent


@router.get("/agents/{agent_id}/tasks")
async def list_agent_tasks(
    agent_id: str, status: str | None = None, limit: int = 50
) -> dict:
    if not wiring.repository.get_agent(agent_id):
        raise HTTPException(status_code=404, detail="agent not found")
    return {
        "tasks": wiring.repository.list_tasks_for_agent(
            agent_id, status=status, limit=limit
        )
    }


@router.get("/agents/{agent_id}/messages")
async def list_agent_messages(
    agent_id: str, unread_only: bool = False, limit: int = 50
) -> dict:
    if not wiring.repository.get_agent(agent_id):
        raise HTTPException(status_code=404, detail="agent not found")
    return {
        "messages": wiring.repository.list_messages_for_agent(
            agent_id, unread_only=unread_only, limit=limit
        )
    }
