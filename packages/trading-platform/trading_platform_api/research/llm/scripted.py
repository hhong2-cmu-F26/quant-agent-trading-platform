"""A scripted chat model for offline tests and keyless dry runs.

It is a real LangChain ``BaseChatModel``, so it composes with prompt templates
(``prompt | llm.bind_tools(tools)``), LangGraph nodes and ``with_structured_output``
exactly like a provider model, but every answer comes from a Python callable.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableLambda
from pydantic import BaseModel, ConfigDict, Field


def _content(message) -> str:
    if isinstance(message, dict):
        content = message.get("content", "")
    elif isinstance(message, tuple):
        content = message[1] if len(message) > 1 else ""
    else:
        content = getattr(message, "content", message)
    return content if isinstance(content, str) else str(content)


def messages_text(messages) -> str:
    """Plain text of a message list (LangChain messages, role dicts or (role, text) tuples)."""
    return "\n".join(_content(m) for m in messages)


Responder = Callable[[list[BaseMessage], list[str]], "AIMessage | str"]
StructuredResponder = Callable[[type[BaseModel], str], "BaseModel | dict | None"]


def _default_responder(messages: list[BaseMessage], tools: list[str]) -> str:
    return "No live model is configured; this is a scripted placeholder report."


def _default_structured(
    schema: type[BaseModel], prompt: str
) -> BaseModel | dict | None:
    from ..graph.schemas import (
        PortfolioDecision,
        ResearchPlan,
        SentimentReport,
        TraderProposal,
    )

    placeholder = "Scripted model: no live analysis was performed."
    if schema is PortfolioDecision:
        return {
            "rating": "Hold",
            "executive_summary": placeholder,
            "investment_thesis": placeholder,
        }
    if schema is ResearchPlan:
        return {
            "recommendation": "Hold",
            "rationale": placeholder,
            "strategic_actions": "None.",
        }
    if schema is TraderProposal:
        return {"action": "Hold", "reasoning": placeholder}
    if schema is SentimentReport:
        return {
            "overall_band": "Neutral",
            "overall_score": 5,
            "confidence": "low",
            "narrative": placeholder,
        }
    return None


class ScriptedChatModel(BaseChatModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    model: str = "scripted"
    responder: Responder = Field(default=_default_responder)
    structured_responder: StructuredResponder = Field(default=_default_structured)
    bound_tools: list[str] = Field(default_factory=list)
    calls: list[dict[str, Any]] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        self.calls.append(
            {
                "kind": "chat",
                "tools": list(self.bound_tools),
                "prompt": messages_text(messages),
            }
        )
        reply = self.responder(messages, list(self.bound_tools))
        message = (
            reply if isinstance(reply, AIMessage) else AIMessage(content=str(reply))
        )
        return ChatResult(generations=[ChatGeneration(message=message)])

    def bind_tools(self, tools, **kwargs):
        names = [
            getattr(t, "name", None) or getattr(t, "__name__", str(t)) for t in tools
        ]
        bound = self.model_copy(update={"bound_tools": names})
        bound.calls = self.calls  # share the call log with the parent model
        return bound

    def with_structured_output(self, schema, **kwargs):
        def run(prompt):
            text = (
                prompt
                if isinstance(prompt, str)
                else messages_text(
                    prompt.to_messages()
                    if hasattr(prompt, "to_messages")
                    else list(prompt)
                )
            )
            self.calls.append(
                {"kind": "structured", "schema": schema.__name__, "prompt": text}
            )
            result = self.structured_responder(schema, text)
            return schema.model_validate(result) if isinstance(result, dict) else result

        return RunnableLambda(run)
