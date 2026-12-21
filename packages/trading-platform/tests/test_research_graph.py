from langchain_core.messages import AIMessage
from langchain_core.tools import tool

from trading_platform_api.research.graph.build import (
    ResearchGraphConfig,
    build_research_graph,
    initial_state,
)
from trading_platform_api.research.llm.factory import LLMPair
from trading_platform_api.research.llm.scripted import ScriptedChatModel, messages_text


def _tool(name):
    @tool(name)
    def t(curr_date: str = "") -> str:
        """Test data tool."""
        return f"{name} data"

    return t


class FakeFeeds:
    def collect(self, ticker, start, end):
        return (
            f"news {start}..{end}",
            "StockTwits: 7 Bullish / 3 Bearish",
            "Reddit: r/stocks likes it",
        )


TOOLS = {
    "market": (_tool("get_stock_data"),),
    "news": (_tool("get_news"),),
    "fundamentals": (_tool("get_fundamentals"),),
    "social": FakeFeeds(),
}


def scripted_pair(always_call_tools=False):
    def responder(messages, tools):
        text = messages_text(messages)
        if tools:
            called = any(getattr(m, "type", "") == "tool" for m in messages)
            if always_call_tools or not called:
                args = (
                    {"start_date": "2024-12-01", "end_date": "2025-01-02"}
                    if tools[0] == "get_stock_data"
                    else {"curr_date": "2025-01-02"}
                )
                return AIMessage(
                    content="",
                    tool_calls=[
                        {"name": tools[0], "args": args, "id": f"c{len(messages)}"}
                    ],
                )
            return f"Report from {tools[0]} analyst."
        for role in (
            "Bull Analyst",
            "Bear Analyst",
            "Aggressive Risk Analyst",
            "Conservative Risk Analyst",
            "Neutral Risk Analyst",
        ):
            if role in text:
                return f"{role} argument."
        return "Analyst wrap-up report."

    def structured(schema, prompt):
        if schema.__name__ == "DataAnswers":
            return {"answers": [2, 30, 300, 50, 5, 1, 1, 54]}
        return {
            "ResearchPlan": {
                "recommendation": "Overweight",
                "rationale": "bull won",
                "strategic_actions": "buy",
            },
            "TraderProposal": {
                "action": "Buy",
                "reasoning": "trend",
                "entry_price": 101.5,
                "stop_loss": 95.0,
                "position_sizing": "5%",
            },
            "PortfolioDecision": {
                "rating": "Overweight",
                "executive_summary": "add",
                "investment_thesis": "trend",
                "claims": [{"text": "The price trend is up.", "evidence": ["E1"]}],
            },
            "SentimentReport": {
                "overall_band": "Mildly Bullish",
                "overall_score": 6.5,
                "confidence": "medium",
                "narrative": "Retail leans bullish.",
            },
        }[schema.__name__]

    quick = ScriptedChatModel(responder=responder, structured_responder=structured)
    deep = ScriptedChatModel(responder=responder, structured_responder=structured)
    return LLMPair(deep=deep, quick=quick)


def test_graph_runs_end_to_end_and_keeps_typed_outputs():
    llms = scripted_pair()
    graph = build_research_graph(llms, TOOLS)
    final = graph.invoke(initial_state("AAPL", "2025-01-02"), {"recursion_limit": 100})

    assert final["market_report"] == "Report from get_stock_data analyst."
    assert final["news_report"] and final["fundamentals_report"]
    assert final["final_rating"] == "Overweight"
    assert final["portfolio_decision"]["rating"] == "Overweight"
    assert final["trader_proposal"]["stop_loss"] == 95.0
    assert "Bull Analyst" in final["investment_debate_state"]["history"]
    assert final["risk_debate_state"]["count"] == 3


def test_analyst_wraps_up_after_tool_round_cap():
    llms = scripted_pair(always_call_tools=True)
    graph = build_research_graph(
        llms, TOOLS, ResearchGraphConfig(analysts=("market",), max_tool_rounds=2)
    )
    final = graph.invoke(initial_state("AAPL", "2025-01-02"), {"recursion_limit": 100})
    assert final["final_rating"] == "Overweight"
    assert final["market_report"]


def test_more_debate_rounds_extend_the_debate():
    llms = scripted_pair()
    graph = build_research_graph(
        llms, TOOLS, ResearchGraphConfig(analysts=("news",), max_debate_rounds=2)
    )
    final = graph.invoke(initial_state("AAPL", "2025-01-02"), {"recursion_limit": 100})
    assert final["investment_debate_state"]["count"] == 4


def test_unknown_or_toolless_analyst_is_rejected():
    import pytest

    with pytest.raises(ValueError):
        build_research_graph(
            scripted_pair(), TOOLS, ResearchGraphConfig(analysts=("crystal_ball",))
        )
    with pytest.raises(ValueError, match="SentimentFeeds"):
        build_research_graph(
            scripted_pair(), {}, ResearchGraphConfig(analysts=("social",))
        )
    with pytest.raises(ValueError):
        build_research_graph(
            scripted_pair(), {}, ResearchGraphConfig(analysts=("market",))
        )


def test_sentiment_analyst_reads_prefetched_feeds_and_writes_structured_report():
    llms = scripted_pair()
    graph = build_research_graph(llms, TOOLS, ResearchGraphConfig(analysts=("social",)))
    final = graph.invoke(initial_state("AAPL", "2025-01-08"), {"recursion_limit": 100})
    assert "Mildly Bullish" in final["sentiment_report"]
    prompt = next(
        c["prompt"] for c in llms.quick.calls if c.get("schema") == "SentimentReport"
    )
    assert "news 2025-01-01..2025-01-08" in prompt and "7 Bullish / 3 Bearish" in prompt
