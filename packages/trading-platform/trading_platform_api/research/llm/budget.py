"""Spend and time limits for research runs, enforced from LangChain callbacks.

A ``RunGuard`` rides along on ``graph.invoke`` and sees every model call in the run.
Before each call it stops the run once the run's wall-clock limit or the day's token
budget is spent; after each call it records token usage and SHA-256 digests of the
prompt and response, which the run keeps as its usage ledger.
"""

from __future__ import annotations

import hashlib
import time
from datetime import UTC, datetime
from zoneinfo import ZoneInfo
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler

from ...core.store import Repository


MARKET_TZ = ZoneInfo("America/New_York")
REFLECTION_USAGE_EVENT = "research_reflection_usage"
# Token use of the triage agent (triage/agent.py), counted in the same daily budget.
TRIAGE_USAGE_EVENT = "triage_usage"
# Token use of the desk's answers (assistants/desk.py).
DESK_USAGE_EVENT = "desk_usage"
# Token use of an analyst plan whose run stopped before it was saved (research/planner.py).
PLANNER_USAGE_EVENT = "research_planner_usage"
USAGE_EVENTS = {
    "retro_usage",
    "data_eval_usage",
    REFLECTION_USAGE_EVENT,
    TRIAGE_USAGE_EVENT,
    DESK_USAGE_EVENT,
    PLANNER_USAGE_EVENT,
}


class BudgetExceeded(RuntimeError):
    pass


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def budget_day(moment: datetime | None = None) -> str:
    """The budget's day: the market date (New York), the same day the scheduler and trade
    dates use, so the budget doesn't reset in the middle of the post-close jobs."""
    moment = moment or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(MARKET_TZ).date().isoformat()


def tokens_spent_today(store: Repository, today: str | None = None) -> int:
    """Tokens recorded on research runs, standalone settlements, triage and desk answers for a
    market date (``budget_day``)."""
    today = today or budget_day()
    total = 0
    for run in store.list_research_runs(limit=10_000):
        if budget_day(run.created_at) == today:
            total += int((run.usage or {}).get("total_tokens", 0))
    for event in store.list_audit_events():
        if (
            event["event_type"] in USAGE_EVENTS
            and event["payload"].get("budget_date") == today
        ):
            total += event["payload"]["total_tokens"]
    return total


class RunGuard(BaseCallbackHandler):
    raise_error = True  # LangChain swallows callback errors unless this is set

    def __init__(
        self,
        max_run_seconds: float | None = None,
        daily_token_budget: int | None = None,
        spent_before: int = 0,
        clock=time.monotonic,
    ):
        self.max_run_seconds = max_run_seconds
        self.daily_token_budget = daily_token_budget
        self.spent_before = spent_before
        self._clock = clock
        self.started = clock()
        self.input_tokens = 0
        self.output_tokens = 0
        self.calls: list[dict[str, Any]] = []
        self._prompts: dict[Any, str] = {}

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def check(self) -> None:
        elapsed = self._clock() - self.started
        if self.max_run_seconds is not None and elapsed > self.max_run_seconds:
            raise BudgetExceeded(
                f"research run exceeded its {self.max_run_seconds:g}s time limit"
            )
        if (
            self.daily_token_budget is not None
            and self.spent_before + self.total_tokens >= self.daily_token_budget
        ):
            raise BudgetExceeded(
                f"daily LLM token budget of {self.daily_token_budget} is spent"
            )

    def usage(self) -> dict[str, Any]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
            "call_count": len(self.calls),
            "calls": self.calls,
        }

    # -- callbacks ----------------------------------------------------------------

    def on_chat_model_start(self, serialized, messages, *, run_id, **kwargs):
        self.check()
        self._prompts[run_id] = "\n".join(
            str(getattr(m, "content", m)) for batch in messages for m in batch
        )

    def on_llm_start(self, serialized, prompts, *, run_id, **kwargs):
        self.check()
        self._prompts[run_id] = "\n".join(prompts)

    def on_llm_end(self, response, *, run_id, **kwargs):
        prompt = self._prompts.pop(run_id, "")
        for batch in response.generations:
            for generation in batch:
                message = getattr(generation, "message", None)
                usage = getattr(message, "usage_metadata", None) or {}
                text = getattr(message, "content", None) or getattr(
                    generation, "text", ""
                )
                tool_calls = getattr(message, "tool_calls", None) or []
                if tool_calls:
                    text = f"{text}\n{tool_calls}"
                self.input_tokens += int(usage.get("input_tokens", 0))
                self.output_tokens += int(usage.get("output_tokens", 0))
                self.calls.append(
                    {
                        "model": (
                            getattr(message, "response_metadata", None) or {}
                        ).get("model_name")
                        or (response.llm_output or {}).get("model_name"),
                        "input_tokens": int(usage.get("input_tokens", 0)),
                        "output_tokens": int(usage.get("output_tokens", 0)),
                        "prompt_sha256": _digest(prompt),
                        "response_sha256": _digest(str(text)),
                    }
                )

    def on_llm_error(self, error, *, run_id, **kwargs):
        self._prompts.pop(run_id, None)
