"""A read-only, tool-using agent whose structured answer cites numbered evidence.

Used by the triage agent (triage/agent.py) and the desk (assistants/desk.py). The model may
call the given tools for a bounded number of rounds; every result is recorded as
evidence ``E1``, ``E2``, ... (research/tools/evidence.py), then the model gives a
structured answer whose ``claims`` cite those ids and code checks them under the
K.1 rules. The tools only read, so the agent changes nothing.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, ClassVar

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from pydantic import BaseModel

from ..research.graph.agents.turn import _as_text
from ..core.store import Repository
from ..research.llm.budget import RunGuard, tokens_spent_today
from ..research.tools.evidence import (
    EvidenceLedger,
    GateConfig,
    check_claims,
    label,
    with_evidence,
)
from ..research.graph.structured import bind_structured, invoke_structured


MAX_TOOL_ROUNDS = 6


@dataclass(frozen=True)
class AgentBrief:
    """What an agent is told: its name, system prompt, the prompt for its final
    answer (it may contain ``{index}``, filled with the evidence index) and the
    answer's schema."""

    name: str
    system_prompt: str
    final_prompt: str
    schema: type[BaseModel]


@dataclass(frozen=True)
class AgentLimits:
    """What an agent runs under: a time limit, the daily token budget, the evidence
    check (None reads it from the environment) and the tool rounds allowed."""

    max_run_seconds: float | None = None
    daily_token_budget: int | None = None
    gate_config: GateConfig | None = None
    max_tool_rounds: int = MAX_TOOL_ROUNDS


class ReadonlyAgent:
    """A read-only agent over a store; a subclass names its ``brief``."""

    brief: ClassVar[AgentBrief]

    def __init__(
        self,
        store: Repository,
        llm: Callable[[], Any],
        limits: AgentLimits | None = None,
    ):
        self.store = store
        self._llm = llm
        self.limits = limits or AgentLimits()
        self.gate_config = self.limits.gate_config or GateConfig.from_env()

    def guard(self) -> RunGuard:
        spent = (
            tokens_spent_today(self.store)
            if self.limits.daily_token_budget is not None
            else 0
        )
        return RunGuard(
            self.limits.max_run_seconds,
            self.limits.daily_token_budget,
            spent_before=spent,
        )

    def converse(
        self, opening: str, tools: list, ledger: EvidenceLedger, guard: RunGuard
    ) -> dict[str, Any]:
        """Run the loop and return {answer, error, evidence, gate, tool_rounds}.

        ``tool_rounds`` is {used, cap, hit_cap}: ``hit_cap`` means the model still
        wanted tools when the last allowed round ended, so the answer may be partial.

        ``ledger`` may already hold evidence the opening message shows (the incident,
        say).
        """
        brief = self.brief
        llm = self._llm()
        # the records these agents read quote outside text, so results are fenced as data
        tools = list(with_evidence(tools, ledger, fenced=True))
        config = {"callbacks": [guard]}
        messages: list[Any] = [
            SystemMessage(content=brief.system_prompt),
            HumanMessage(content=opening),
        ]
        used, hit_cap = self._tool_rounds(
            llm.bind_tools(tools), messages, tools, config
        )
        prompt = _as_text(messages) + [
            HumanMessage(
                content=brief.final_prompt.format(index=ledger.index() or "(none)")
            )
        ]
        structured = bind_structured(llm, brief.schema, brief.name)
        answer = invoke_structured(
            structured.with_config(config) if structured else None, prompt, brief.name
        )
        rounds = {
            "used": used,
            "cap": self.limits.max_tool_rounds,
            "hit_cap": hit_cap,
        }
        return self._result(answer, ledger, rounds)

    def _tool_rounds(
        self, bound: Any, messages: list[Any], tools: list, config: dict
    ) -> tuple[int, bool]:
        """Let the model call tools for up to ``cap`` rounds, appending each exchange to
        ``messages``; returns (rounds used, whether the cap cut it off)."""
        cap = self.limits.max_tool_rounds
        by_name = {t.name: t for t in tools}
        used, hit_cap = 0, False
        for round_number in range(cap):
            reply = bound.invoke(messages, config=config)
            messages.append(reply)
            if not getattr(reply, "tool_calls", None):
                break
            used = round_number + 1
            # still asking for tools in the last allowed round: the cap cut it off
            hit_cap = used == cap
            for call in reply.tool_calls:
                chosen = by_name.get(call["name"])
                output = (
                    chosen.invoke(call.get("args") or {})
                    if chosen is not None
                    else f"<no tool named {call['name']}>"
                )
                messages.append(
                    ToolMessage(
                        content=str(output), tool_call_id=call["id"], name=call["name"]
                    )
                )
        return used, hit_cap

    def _result(
        self, answer: Any, ledger: EvidenceLedger, rounds: dict[str, Any]
    ) -> dict[str, Any]:
        evidence = [item.as_dict() for item in ledger.items()]
        if answer is None:
            return {
                "answer": None,
                "error": "the model returned no structured answer",
                "evidence": evidence,
                "gate": None,
                "tool_rounds": rounds,
            }
        if isinstance(answer, dict):
            answer = self.brief.schema.model_validate(answer)
        data = answer.model_dump(mode="json")
        gate = check_claims(data.get("claims") or [], ledger, self.gate_config)
        return {
            "answer": data,
            "error": None,
            "evidence": evidence,
            "gate": gate,
            "tool_rounds": rounds,
        }


def opening_with_evidence(ledger: EvidenceLedger, evidence_id: str, tool: str) -> str:
    """The labelled text of evidence already in the ledger, for an opening message."""
    item = ledger.get(evidence_id)
    return label(evidence_id, tool, item.text if item else "", fenced=True)


def call_tool(name: str, live: Callable[[], str]) -> str:
    """Run one read tool; an error becomes its result, since it is evidence, not a crash."""
    try:
        return live()
    except Exception as exc:  # noqa: BLE001 - a tool error is evidence, not a crash
        return f"<{name} failed: {type(exc).__name__}: {exc}>"


def scan_note(scanned: int, cap: int, what: str) -> str:
    """A line telling the model a scan stopped at its cap, or "" when it didn't."""
    if scanned < cap:
        return ""
    return (
        f"\n<the search stopped at {cap} {what}; others may exist that were not "
        "searched, so a record missing here may still exist>"
    )
