from langchain_core.messages import AIMessage
from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
from langchain_core.tools import tool

from trading_platform_api.research.llm.factory import LLMPair, LLMSettings
from trading_platform_api.research.graph.schemas import PortfolioDecision
from trading_platform_api.research.llm.scripted import ScriptedChatModel
from trading_platform_api.research.graph.structured import (
    bind_structured,
    invoke_structured,
)


@tool
def get_price(symbol: str) -> str:
    """Price lookup."""
    return "100"


def test_scripted_model_composes_with_prompts_and_tools():
    def responder(messages, tools):
        if tools and not any(getattr(m, "type", "") == "tool" for m in messages):
            return AIMessage(
                content="",
                tool_calls=[
                    {"name": "get_price", "args": {"symbol": "AAPL"}, "id": "1"}
                ],
            )
        return "final report"

    llm = ScriptedChatModel(responder=responder)
    prompt = ChatPromptTemplate.from_messages(
        [("system", "be useful"), MessagesPlaceholder("messages")]
    )
    first = (prompt | llm.bind_tools([get_price])).invoke(
        {"messages": [("human", "go")]}
    )
    assert first.tool_calls[0]["name"] == "get_price"
    assert llm.calls[0]["tools"] == ["get_price"]
    assert (prompt | llm).invoke(
        {"messages": [("human", "go")]}
    ).content == "final report"


def test_scripted_structured_output_and_keyless_provider():
    pair = LLMPair.from_settings(LLMSettings(provider="scripted"))
    decision = invoke_structured(
        bind_structured(pair.deep, PortfolioDecision, "PM"), "decide", "PM"
    )
    assert isinstance(decision, PortfolioDecision) and decision.rating.value == "Hold"
    assert pair.deep.calls[-1]["schema"] == "PortfolioDecision"
