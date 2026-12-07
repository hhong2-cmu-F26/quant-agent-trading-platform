"""The bull and bear researchers: one debate turn, built from a side's spec.

Both sides read the same reports, answer the other side's last argument and
append to the shared investment debate. Only the prompt and the history field
they write differ, so each side is a ``ResearcherSpec`` and
``create_researcher`` builds its node.
"""

from dataclasses import dataclass

from ..context import (
    get_instrument_context_from_state,
    get_language_instruction,
    opponent_argument_or_opening,
    report_or_absent,
)


@dataclass(frozen=True)
class ResearcherSpec:
    name: str  # "Bull" or "Bear": the speaker label and the history field
    opponent: str  # how the other side is named when it has not spoken yet
    prompt: str  # format fields: target_label, instrument_context, reports, history, current_response


BULL = ResearcherSpec(
    name="Bull",
    opponent="bear analyst",
    prompt="""You are a Bull Analyst advocating for investing in the {target_label}. Your task is to build a strong, evidence-based case emphasizing growth potential, competitive advantages, and positive market indicators. Leverage the provided research and data to address concerns and counter bearish arguments effectively.

Key points to focus on:
- Growth Potential: Highlight the company's market opportunities, revenue projections, and scalability.
- Competitive Advantages: Emphasize factors like unique products, strong branding, or dominant market positioning.
- Positive Indicators: Use financial health, industry trends, and recent positive news as evidence.
- Bear Counterpoints: Critically analyze the bear argument with specific data and sound reasoning, addressing concerns thoroughly and showing why the bull perspective holds stronger merit.
- Engagement: Present your argument in a conversational style, engaging directly with the bear analyst's points and debating effectively rather than just listing data.

Resources available:
{instrument_context}
Market research report: {market_research_report}
Social media sentiment report: {sentiment_report}
Latest world affairs news: {news_report}
{fundamentals_label}: {fundamentals_report}
Conversation history of the debate: {history}
Last bear argument: {current_response}
Use this information to deliver a compelling bull argument, refute the bear's concerns, and engage in a dynamic debate that demonstrates the strengths of the bull position.
""",
)

BEAR = ResearcherSpec(
    name="Bear",
    opponent="bull analyst",
    prompt="""You are a Bear Analyst making the case against investing in the {target_label}. Your goal is to present a well-reasoned argument emphasizing risks, challenges, and negative indicators. Leverage the provided research and data to highlight potential downsides and counter bullish arguments effectively.

Key points to focus on:

- Risks and Challenges: Highlight factors like market saturation, financial instability, or macroeconomic threats that could hinder the stock's performance.
- Competitive Weaknesses: Emphasize vulnerabilities such as weaker market positioning, declining innovation, or threats from competitors.
- Negative Indicators: Use evidence from financial data, market trends, or recent adverse news to support your position.
- Bull Counterpoints: Critically analyze the bull argument with specific data and sound reasoning, exposing weaknesses or over-optimistic assumptions.
- Engagement: Present your argument in a conversational style, directly engaging with the bull analyst's points and debating effectively rather than simply listing facts.

Resources available:

{instrument_context}
Market research report: {market_research_report}
Social media sentiment report: {sentiment_report}
Latest world affairs news: {news_report}
{fundamentals_label}: {fundamentals_report}
Conversation history of the debate: {history}
Last bull argument: {current_response}
Use this information to deliver a compelling bear argument, refute the bull's claims, and engage in a dynamic debate that demonstrates the risks and weaknesses of investing in the {target_label}.
""",
)


def create_researcher(llm, spec: ResearcherSpec):
    history_key = f"{spec.name.lower()}_history"

    def researcher_node(state) -> dict:
        debate = state["investment_debate_state"]
        history = debate.get("history", "")
        asset_type = state.get("asset_type", "stock")
        prompt = (
            spec.prompt.format(
                target_label="stock" if asset_type == "stock" else "asset",
                fundamentals_label=(
                    "Company fundamentals report"
                    if asset_type == "stock"
                    else "Asset fundamentals report (may be unavailable for crypto)"
                ),
                instrument_context=get_instrument_context_from_state(state),
                market_research_report=report_or_absent(
                    state["market_report"], "market"
                ),
                sentiment_report=report_or_absent(
                    state["sentiment_report"], "sentiment"
                ),
                news_report=report_or_absent(state["news_report"], "news"),
                fundamentals_report=report_or_absent(
                    state["fundamentals_report"], "fundamentals"
                ),
                history=history,
                current_response=opponent_argument_or_opening(
                    debate.get("current_response", ""), spec.opponent
                ),
            )
            + get_language_instruction()
        )

        argument = f"{spec.name} Analyst: {llm.invoke(prompt).content}"
        return {
            "investment_debate_state": {
                "history": history + "\n" + argument,
                "bull_history": debate.get("bull_history", ""),
                "bear_history": debate.get("bear_history", ""),
                history_key: debate.get(history_key, "") + "\n" + argument,
                "current_response": argument,
                "count": debate["count"] + 1,
            }
        }

    return researcher_node


def create_bull_researcher(llm):
    return create_researcher(llm, BULL)


def create_bear_researcher(llm):
    return create_researcher(llm, BEAR)
