from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder

from ...credit.leans import LEAN_INSTRUCTION
from .turn import take_turn
from ..context import (
    get_credit_record_from_state,
    get_instrument_context_from_state,
    get_language_instruction,
)


# Upstream's guidance for each tool; the prompt names only the tools this run offers
# (FRED needs a key, Polymarket can be switched off).
_TOOL_GUIDE = {
    "get_news": "get_news(start_date, end_date) for news about the {asset_label} under analysis",
    "get_global_news": "get_global_news(curr_date, look_back_days, limit) for broader macroeconomic news",
    "get_macro_indicators": "get_macro_indicators(indicator, curr_date, look_back_days) to ground macro commentary "
    "in actual data from FRED (e.g. 'cpi', 'core_pce', 'unemployment', 'fed_funds_rate', "
    "'10y_treasury', 'yield_curve')",
    "get_prediction_markets": "get_prediction_markets(topic, limit) for live market-implied probabilities of "
    "forward-looking events (e.g. 'Fed rate cut', 'recession 2026', geopolitical or "
    "sector events)",
    "get_politician_trades": "get_politician_trades(curr_date) for US politicians' disclosed trades in the "
    "{asset_label} (historical STOCK Act disclosures that lag by up to 45 days; context, "
    "not a signal)",
}
from ..structured import CITE_EVIDENCE


def create_news_analyst(llm, tools):
    def news_analyst_node(state):
        current_date = state["trade_date"]
        asset_type = state.get("asset_type", "stock")
        asset_label = "company" if asset_type == "stock" else "asset"
        instrument_context = get_instrument_context_from_state(state)

        system_message = (
            "You are a news researcher tasked with analyzing recent news and trends over the past week. Please write a comprehensive report of the current state of the world that is relevant for trading and macroeconomics. Use the available tools: "
            + "; ".join(
                _TOOL_GUIDE[t.name].format(asset_label=asset_label)
                for t in tools
                if t.name in _TOOL_GUIDE
            )
            + ". Provide specific, actionable insights with supporting evidence to help traders make informed decisions."
            + """ Make sure to append a Markdown table at the end of the report to organize key points in the report, organized and easy to read."""
            + get_credit_record_from_state(state, "news_analyst")
            + LEAN_INSTRUCTION
            + get_language_instruction()
        )

        prompt = ChatPromptTemplate.from_messages(
            [
                (
                    "system",
                    "You are a helpful AI assistant, collaborating with other assistants."
                    " Use the provided tools to progress towards answering the question."
                    " If you are unable to fully answer, that's OK; another assistant with different tools"
                    " will help where you left off. Execute what you can to make progress. "
                    + CITE_EVIDENCE
                    + " Report what your tools support; another agent decides the trade."
                    " You have access to the following tools: {tool_names}."
                    " Today's date is {current_date}; treat it as 'now' for all analysis and tool-call date ranges. {instrument_context}\n"
                    "{system_message}",
                ),
                MessagesPlaceholder(variable_name="messages"),
            ]
        )

        prompt = prompt.partial(system_message=system_message)
        prompt = prompt.partial(tool_names=", ".join([tool.name for tool in tools]))
        prompt = prompt.partial(current_date=current_date)
        prompt = prompt.partial(instrument_context=instrument_context)

        result, report = take_turn(prompt, llm, tools, state["messages"])

        return {
            "messages": [result],
            "news_report": report,
        }

    return news_analyst_node
