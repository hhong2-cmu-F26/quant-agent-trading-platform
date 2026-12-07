"""The multi-agent research graph: analysts -> bull/bear debate -> research
manager -> trader -> risk debate -> portfolio manager."""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass
from typing import Any, TypedDict

from langchain_core.messages import HumanMessage
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode

from .agents.researcher import create_bear_researcher, create_bull_researcher
from .agents.risk_debator import (
    create_aggressive_debator,
    create_conservative_debator,
    create_neutral_debator,
)
from .agents.fundamentals_analyst import create_fundamentals_analyst
from .agents.market_analyst import create_market_analyst
from .agents.news_analyst import create_news_analyst
from .agents.portfolio_manager import create_portfolio_manager
from .agents.research_manager import create_research_manager
from .agents.sentiment_analyst import create_sentiment_analyst
from .agents.trader import create_trader
from ..tools.evidence import EvidenceFeeds, EvidenceLedger, with_evidence
from .agents.turn import WRAP_UP
from ..llm.factory import LLMPair
from .state import AgentState, InvestDebateState, RiskDebateState

logger = logging.getLogger(__name__)

DEBATE_PATH_MAP = {
    name: name for name in ("Bull Researcher", "Bear Researcher", "Research Manager")
}
RISK_PATH_MAP = {
    name: name
    for name in (
        "Aggressive Analyst",
        "Conservative Analyst",
        "Neutral Analyst",
        "Portfolio Manager",
    )
}
ANALYSTS = {
    # key: (node name, report key, factory)
    "market": ("Market Analyst", "market_report", create_market_analyst),
    "news": ("News Analyst", "news_report", create_news_analyst),
    "fundamentals": (
        "Fundamentals Analyst",
        "fundamentals_report",
        create_fundamentals_analyst,
    ),
}
# The sentiment analyst ("social", upstream's key) fetches its sources before
# calling the model, so it is a single node fed a SentimentFeeds, not a tool loop.
SENTIMENT_KEY = "social"
DEFAULT_ANALYSTS = ("market", "social", "news", "fundamentals")


@dataclass(frozen=True)
class ResearchGraphConfig:
    analysts: tuple[str, ...] = DEFAULT_ANALYSTS
    max_debate_rounds: int = 1
    max_risk_rounds: int = 1
    max_tool_rounds: int = 6
    recursion_limit: int = 100


class ConditionalLogic:
    def __init__(self, max_debate_rounds: int = 1, max_risk_rounds: int = 1):
        self.max_debate_rounds = max_debate_rounds
        self.max_risk_rounds = max_risk_rounds

    def should_continue_debate(self, state) -> str:
        debate = state["investment_debate_state"]
        if debate["count"] >= 2 * self.max_debate_rounds:
            return "Research Manager"
        return (
            "Bear Researcher"
            if debate["current_response"].startswith("Bull")
            else "Bull Researcher"
        )

    def should_continue_risk_analysis(self, state) -> str:
        risk = state["risk_debate_state"]
        if risk["count"] >= 3 * self.max_risk_rounds:
            return "Portfolio Manager"
        if risk["latest_speaker"].startswith("Aggressive"):
            return "Conservative Analyst"
        if risk["latest_speaker"].startswith("Conservative"):
            return "Neutral Analyst"
        return "Aggressive Analyst"


def _analyst_graph(names: tuple[str, str], agent, tools: tuple, max_tool_rounds: int):
    """One analyst (its node name and report key) on a private message history;
    returns only its report.

    After ``max_tool_rounds`` rounds of tool calls it is told to write its report,
    so a model that keeps calling tools cannot exhaust the recursion limit.
    """
    node_name, report_key = names
    output = TypedDict(
        f"{report_key.title().replace('_', '')}Output", {report_key: str}
    )
    graph = StateGraph(AgentState, output_schema=output)
    graph.add_node("agent", agent)
    graph.add_edge(START, "agent")

    def rounds(messages) -> int:
        return sum(1 for m in messages if getattr(m, "tool_calls", None))

    def tools_or_done(state) -> str:
        return "tools" if state["messages"][-1].tool_calls else END

    def more_or_wrap_up(state) -> str:
        return "wrap_up" if rounds(state["messages"]) >= max_tool_rounds else "agent"

    def wrap_up(state):
        calls = Counter(
            c["name"]
            for m in state["messages"]
            for c in (getattr(m, "tool_calls", None) or [])
        )
        logger.warning(
            "%s used its %d tool rounds (%s); asking for its report",
            node_name,
            max_tool_rounds,
            ", ".join(f"{n} x{c}" for n, c in calls.most_common()),
        )
        return agent({**state, "messages": [*state["messages"], HumanMessage(WRAP_UP)]})

    graph.add_node("tools", ToolNode(list(tools)))
    graph.add_node("wrap_up", wrap_up)
    graph.add_conditional_edges("agent", tools_or_done, ["tools", END])
    graph.add_conditional_edges("tools", more_or_wrap_up, ["agent", "wrap_up"])
    graph.add_edge("wrap_up", END)
    return graph.compile()


@dataclass(frozen=True)
class GraphHooks:
    """What a compiled graph is attached to: a checkpointer that makes it resumable,
    and an evidence ledger that records and labels every tool result (the Portfolio
    Manager then sees the index and cites it)."""

    checkpointer: Any = None
    evidence: EvidenceLedger | None = None


def build_research_graph(
    llms: LLMPair,
    tools: dict[str, tuple],
    config: ResearchGraphConfig | None = None,
    hooks: GraphHooks | None = None,
):
    """Compile the graph. ``tools`` maps analyst key -> its LangChain tools."""
    config = config or ResearchGraphConfig()
    hooks = hooks or GraphHooks()
    if not config.analysts:
        raise ValueError("at least one analyst must be selected")
    workflow = StateGraph(AgentState)
    analysts = _Analysts(llms, tools, config.max_tool_rounds, hooks.evidence)
    analyst_nodes = []
    for key in config.analysts:
        name, node = analysts.node(key)
        workflow.add_node(name, node)
        analyst_nodes.append(name)
    _add_debaters(workflow, llms, hooks.evidence)
    _wire(workflow, analyst_nodes, config)
    return workflow.compile(checkpointer=hooks.checkpointer)


@dataclass(frozen=True)
class _Analysts:
    """Builds each analyst's node on the quick model with its tools."""

    llms: LLMPair
    tools: dict[str, tuple]
    max_tool_rounds: int
    evidence: EvidenceLedger | None

    def node(self, key: str) -> tuple[str, Any]:
        if key in (SENTIMENT_KEY, "sentiment"):
            return "Sentiment Analyst", self._sentiment()
        if key not in ANALYSTS:
            raise ValueError(f"unknown analyst key: {key}")
        node_name, report_key, factory = ANALYSTS[key]
        analyst_tools = tuple(self.tools.get(key, ()))
        if not analyst_tools:
            raise ValueError(f"analyst {key!r} has no tools")
        if self.evidence is not None:
            analyst_tools = with_evidence(analyst_tools, self.evidence)
        return node_name, _analyst_graph(
            (node_name, report_key),
            factory(self.llms.quick, analyst_tools),
            analyst_tools,
            self.max_tool_rounds,
        )

    def _sentiment(self):
        feeds = self.tools.get(SENTIMENT_KEY)
        if feeds is None:
            raise ValueError(
                "the sentiment analyst needs tools['social'] (a SentimentFeeds)"
            )
        if self.evidence is not None:
            feeds = EvidenceFeeds(feeds, self.evidence)
        return create_sentiment_analyst(self.llms.quick, feeds)


def _add_debaters(
    workflow: StateGraph, llms: LLMPair, evidence: EvidenceLedger | None
) -> None:
    """The researchers, managers, trader and risk debaters after the analysts."""
    workflow.add_node("Bull Researcher", create_bull_researcher(llms.quick))
    workflow.add_node("Bear Researcher", create_bear_researcher(llms.quick))
    workflow.add_node("Research Manager", create_research_manager(llms.deep))
    workflow.add_node("Trader", create_trader(llms.quick))
    workflow.add_node("Aggressive Analyst", create_aggressive_debator(llms.quick))
    workflow.add_node("Conservative Analyst", create_conservative_debator(llms.quick))
    workflow.add_node("Neutral Analyst", create_neutral_debator(llms.quick))
    workflow.add_node(
        "Portfolio Manager", create_portfolio_manager(llms.deep, evidence)
    )


def _wire(
    workflow: StateGraph, analyst_nodes: list[str], config: ResearchGraphConfig
) -> None:
    logic = ConditionalLogic(config.max_debate_rounds, config.max_risk_rounds)
    # Analysts run side by side; the debate starts once every report is in.
    for node in analyst_nodes:
        workflow.add_edge(START, node)
    workflow.add_edge(analyst_nodes, "Bull Researcher")
    for node in ("Bull Researcher", "Bear Researcher"):
        workflow.add_conditional_edges(
            node, logic.should_continue_debate, DEBATE_PATH_MAP
        )
    workflow.add_edge("Research Manager", "Trader")
    workflow.add_edge("Trader", "Aggressive Analyst")
    for node in ("Aggressive Analyst", "Conservative Analyst", "Neutral Analyst"):
        workflow.add_conditional_edges(
            node, logic.should_continue_risk_analysis, RISK_PATH_MAP
        )
    workflow.add_edge("Portfolio Manager", END)


@dataclass(frozen=True)
class GraphContext:
    """What the agents are told beside the symbol and date: the instrument, the
    portfolio, past decisions and the agents' credit records."""

    instrument: str = ""
    portfolio: str = ""
    past: str = ""
    credit_records: dict[str, str] | None = None


def initial_state(
    symbol: str, trade_date: str, context: GraphContext | None = None
) -> dict[str, Any]:
    context = context or GraphContext()
    return {
        "messages": [("human", symbol)],
        "company_of_interest": symbol,
        "asset_type": "stock",
        "instrument_context": context.instrument,
        "trade_date": str(trade_date),
        "past_context": context.past,
        "credit_records": dict(context.credit_records or {}),
        "portfolio_context": context.portfolio,
        "investment_debate_state": InvestDebateState(
            bull_history="", bear_history="", history="", current_response="", count=0
        ),
        "risk_debate_state": RiskDebateState(
            aggressive_history="",
            conservative_history="",
            neutral_history="",
            history="",
            latest_speaker="",
            current_aggressive_response="",
            current_conservative_response="",
            current_neutral_response="",
            count=0,
        ),
        "market_report": "",
        "fundamentals_report": "",
        "sentiment_report": "",
        "news_report": "",
        "trader_proposal": None,
        "portfolio_decision": None,
    }
