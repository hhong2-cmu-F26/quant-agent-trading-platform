# Adapted from TradingAgents tradingagents/graph/{setup,conditional_logic,propagation,
# analyst_execution}.py (Apache-2.0, upstream 8b22d43). Modified for
# quant-agent-trading-platform: tools and feeds come from platform toolkits, and no memory or report files here (the caller persists the run).
# See third_party/README.md.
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

from .agents.aggressive_debator import create_aggressive_debator
from .agents.bear_researcher import create_bear_researcher
from .agents.bull_researcher import create_bull_researcher
from .agents.conservative_debator import create_conservative_debator
from .agents.fundamentals_analyst import create_fundamentals_analyst
from .agents.market_analyst import create_market_analyst
from .agents.neutral_debator import create_neutral_debator
from .agents.news_analyst import create_news_analyst
from .agents.portfolio_manager import create_portfolio_manager
from .agents.research_manager import create_research_manager
from .agents.sentiment_analyst import create_sentiment_analyst
from .agents.trader import create_trader
from .evidence import EvidenceFeeds, EvidenceLedger, with_evidence
from .agents.turn import WRAP_UP
from .llm import LLMPair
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


def _analyst_graph(
    node_name: str, report_key: str, agent, tools: tuple, max_tool_rounds: int
):
    """One analyst on a private message history; returns only its report.

    After ``max_tool_rounds`` rounds of tool calls it is told to write its report,
    so a model that keeps calling tools cannot exhaust the recursion limit.
    """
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


def build_research_graph(
    llms: LLMPair,
    tools: dict[str, tuple],
    config: ResearchGraphConfig | None = None,
    checkpointer: Any = None,
    evidence: EvidenceLedger | None = None,
):
    """Compile the graph. ``tools`` maps analyst key -> its LangChain tools.

    With an ``evidence`` ledger, every tool result is recorded and labeled with an
    evidence id, and the Portfolio Manager sees the index and cites it.
    """
    config = config or ResearchGraphConfig()
    if not config.analysts:
        raise ValueError("at least one analyst must be selected")
    logic = ConditionalLogic(config.max_debate_rounds, config.max_risk_rounds)
    workflow = StateGraph(AgentState)

    analyst_nodes = []
    for key in config.analysts:
        if key in (SENTIMENT_KEY, "sentiment"):
            feeds = tools.get(SENTIMENT_KEY)
            if feeds is None:
                raise ValueError(
                    "the sentiment analyst needs tools['social'] (a SentimentFeeds)"
                )
            if evidence is not None:
                feeds = EvidenceFeeds(feeds, evidence)
            workflow.add_node(
                "Sentiment Analyst", create_sentiment_analyst(llms.quick, feeds)
            )
            analyst_nodes.append("Sentiment Analyst")
            continue
        if key not in ANALYSTS:
            raise ValueError(f"unknown analyst key: {key}")
        node_name, report_key, factory = ANALYSTS[key]
        analyst_tools = tuple(tools.get(key, ()))
        if not analyst_tools:
            raise ValueError(f"analyst {key!r} has no tools")
        if evidence is not None:
            analyst_tools = with_evidence(analyst_tools, evidence)
        workflow.add_node(
            node_name,
            _analyst_graph(
                node_name,
                report_key,
                factory(llms.quick, analyst_tools),
                analyst_tools,
                config.max_tool_rounds,
            ),
        )
        analyst_nodes.append(node_name)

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
    return workflow.compile(checkpointer=checkpointer)


def initial_state(
    symbol: str,
    trade_date: str,
    *,
    instrument_context: str = "",
    portfolio_context: str = "",
    past_context: str = "",
) -> dict[str, Any]:
    return {
        "messages": [("human", symbol)],
        "company_of_interest": symbol,
        "asset_type": "stock",
        "instrument_context": instrument_context,
        "trade_date": str(trade_date),
        "past_context": past_context,
        "portfolio_context": portfolio_context,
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
