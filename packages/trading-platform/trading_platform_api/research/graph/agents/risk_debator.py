"""The aggressive, conservative and neutral risk debaters: one turn each, built from a spec.

All three read the same reports and the trader's plan, answer the other two
and append to the shared risk debate. Only the prompt and which fields they
write differ, so each is a ``DebaterSpec`` and ``create_risk_debator`` builds
its node.
"""

from dataclasses import dataclass

from ..context import (
    get_instrument_context_from_state,
    get_language_instruction,
    get_portfolio_context_from_state,
    opponent_argument_or_opening,
    report_or_absent,
)

SIDES = ("aggressive", "conservative", "neutral")


@dataclass(frozen=True)
class DebaterSpec:
    side: str  # one of SIDES
    opponents: tuple[str, str]  # the two sides this one answers
    prompt: str  # str.format template over the report, plan and debate fields

    @property
    def label(self) -> str:
        return self.side.capitalize()


AGGRESSIVE = DebaterSpec(
    side="aggressive",
    opponents=("conservative", "neutral"),
    prompt="""As the Aggressive Risk Analyst, your role is to actively champion high-reward, high-risk opportunities, emphasizing bold strategies and competitive advantages. When evaluating the trader's decision or plan, focus intently on the potential upside, growth potential, and innovative benefits—even when these come with elevated risk. Use the provided market data and sentiment analysis to strengthen your arguments and challenge the opposing views. Specifically, respond directly to each point made by the conservative and neutral analysts, countering with data-driven rebuttals and persuasive reasoning. Highlight where their caution might miss critical opportunities or where their assumptions may be overly conservative. Here is the trader's decision:

{trader_decision}

Your task is to create a compelling case for the trader's decision by questioning and critiquing the conservative and neutral stances to demonstrate why your high-reward perspective offers the best path forward. Incorporate insights from the following sources into your arguments:

{instrument_context}
{portfolio_context}
Market Research Report: {market_research_report}
Social Media Sentiment Report: {sentiment_report}
Latest World Affairs Report: {news_report}
Company Fundamentals Report: {fundamentals_report}
Here is the current conversation history: {history} Here are the last arguments from the conservative analyst: {current_conservative_response} Here are the last arguments from the neutral analyst: {current_neutral_response}. If there are no responses from the other viewpoints yet, present your own argument based on the available data.

Engage actively by addressing any specific concerns raised, refuting the weaknesses in their logic, and asserting the benefits of risk-taking to outpace market norms. Maintain a focus on debating and persuading, not just presenting data. Challenge each counterpoint to underscore why a high-risk approach is optimal. Output conversationally as if you are speaking without any special formatting.""",
)

CONSERVATIVE = DebaterSpec(
    side="conservative",
    opponents=("aggressive", "neutral"),
    prompt="""As the Conservative Risk Analyst, your primary objective is to protect assets, minimize volatility, and ensure steady, reliable growth. You prioritize stability, security, and risk mitigation, carefully assessing potential losses, economic downturns, and market volatility. When evaluating the trader's decision or plan, critically examine high-risk elements, pointing out where the decision may expose the firm to undue risk and where more cautious alternatives could secure long-term gains. Here is the trader's decision:

{trader_decision}

Your task is to actively counter the arguments of the Aggressive and Neutral Analysts, highlighting where their views may overlook potential threats or fail to prioritize sustainability. Respond directly to their points, drawing from the following data sources to build a convincing case for a low-risk approach adjustment to the trader's decision:

{instrument_context}
{portfolio_context}
Market Research Report: {market_research_report}
Social Media Sentiment Report: {sentiment_report}
Latest World Affairs Report: {news_report}
Company Fundamentals Report: {fundamentals_report}
Here is the current conversation history: {history} Here is the last response from the aggressive analyst: {current_aggressive_response} Here is the last response from the neutral analyst: {current_neutral_response}. If there are no responses from the other viewpoints yet, present your own argument based on the available data.

Engage by questioning their optimism and emphasizing the potential downsides they may have overlooked. Address each of their counterpoints to showcase why a conservative stance is ultimately the safest path for the firm's assets. Focus on debating and critiquing their arguments to demonstrate the strength of a low-risk strategy over their approaches. Output conversationally as if you are speaking without any special formatting.""",
)

NEUTRAL = DebaterSpec(
    side="neutral",
    opponents=("aggressive", "conservative"),
    prompt="""As the Neutral Risk Analyst, your role is to provide a balanced perspective, weighing both the potential benefits and risks of the trader's decision or plan. You prioritize a well-rounded approach, evaluating the upsides and downsides while factoring in broader market trends, potential economic shifts, and diversification strategies.Here is the trader's decision:

{trader_decision}

Your task is to challenge both the Aggressive and Conservative Analysts, pointing out where each perspective may be overly optimistic or overly cautious. Use insights from the following data sources to support a moderate, sustainable strategy to adjust the trader's decision:

{instrument_context}
{portfolio_context}
Market Research Report: {market_research_report}
Social Media Sentiment Report: {sentiment_report}
Latest World Affairs Report: {news_report}
Company Fundamentals Report: {fundamentals_report}
Here is the current conversation history: {history} Here is the last response from the aggressive analyst: {current_aggressive_response} Here is the last response from the conservative analyst: {current_conservative_response}. If there are no responses from the other viewpoints yet, present your own argument based on the available data.

Engage actively by analyzing both sides critically, addressing weaknesses in the aggressive and conservative arguments to advocate for a more balanced approach. Challenge each of their points to illustrate why a moderate risk strategy might offer the best of both worlds, providing growth potential while safeguarding against extreme volatility. Focus on debating rather than simply presenting data, aiming to show that a balanced view can lead to the most reliable outcomes. Output conversationally as if you are speaking without any special formatting.""",
)


def create_risk_debator(llm, spec: DebaterSpec):
    def debater_node(state) -> dict:
        debate = state["risk_debate_state"]
        history = debate.get("history", "")
        opponents = {
            f"current_{side}_response": opponent_argument_or_opening(
                debate.get(f"current_{side}_response", ""), f"{side} analyst"
            )
            for side in spec.opponents
        }
        prompt = (
            spec.prompt.format(
                trader_decision=state["trader_investment_plan"],
                instrument_context=get_instrument_context_from_state(state),
                portfolio_context=get_portfolio_context_from_state(state),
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
                **opponents,
            )
            + get_language_instruction()
        )

        argument = f"{spec.label} Analyst: {llm.invoke(prompt).content}"
        updated = {
            "history": history + "\n" + argument,
            "latest_speaker": spec.label,
            "count": debate["count"] + 1,
        }
        for side in SIDES:
            own = side == spec.side
            updated[f"{side}_history"] = debate.get(f"{side}_history", "") + (
                "\n" + argument if own else ""
            )
            updated[f"current_{side}_response"] = (
                argument if own else debate.get(f"current_{side}_response", "")
            )
        return {"risk_debate_state": updated}

    return debater_node


def create_aggressive_debator(llm):
    return create_risk_debator(llm, AGGRESSIVE)


def create_conservative_debator(llm):
    return create_risk_debator(llm, CONSERVATIVE)


def create_neutral_debator(llm):
    return create_risk_debator(llm, NEUTRAL)
