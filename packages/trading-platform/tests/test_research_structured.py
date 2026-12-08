from trading_platform_api.research.graph.rating import (
    RATING_REVIEW,
    extract_rating,
    is_review,
    parse_rating,
    run_rating,
)
from trading_platform_api.research.graph.schemas import (
    PortfolioDecision,
    PortfolioRating,
    TraderAction,
    TraderProposal,
    render_pm_decision,
    render_trader_proposal,
)
from trading_platform_api.research.graph.structured import (
    bind_structured,
    invoke_structured,
)


def test_rating_parser_reads_labels_and_returns_review_when_absent():
    assert extract_rating("**Rating**: Overweight\n\nmore") == "Overweight"
    assert extract_rating("Rating：Sell") == "Sell"
    assert extract_rating("We are not a Sell here.") is None
    assert parse_rating("no rating anywhere") == RATING_REVIEW
    assert is_review(parse_rating(""))
    assert extract_rating("Rating Scale: Buy, Hold, Sell\nRating: Hold") == "Hold"


def test_run_rating_prefers_typed_rating():
    assert (
        run_rating({"final_rating": "Buy", "final_trade_decision": "Rating: Sell"})
        == "Buy"
    )
    assert run_rating({"final_trade_decision": "Rating: Sell"}) == "Sell"


def test_explicit_review_rating_takes_precedence_over_later_consensus():
    decision = "**Rating**: REVIEW\nConsensus rating: Buy"
    assert extract_rating(decision) == RATING_REVIEW
    assert run_rating({"final_trade_decision": decision}) == RATING_REVIEW


def test_another_partys_rating_is_not_the_decision():
    # A quoted rating opening the text is someone else's, not the call.
    assert extract_rating("Consensus rating: Buy\n\n**Rating**: Sell") == "Sell"
    assert extract_rating("Trader's rating: Buy\nOur rating: Underweight") == (
        "Underweight"
    )
    # The decision's own opening line may be the list item the prompt asks for.
    assert extract_rating("- **Rating**: Overweight\n\nThesis follows.") == (
        "Overweight"
    )
    assert extract_rating("## Final Rating - Hold") == "Hold"
    assert extract_rating(
        "**Portfolio Manager Rating**: Sell\nanalyst rating: Buy"
    ) == ("Sell")
    # Ratings that differ, with nothing marking which is the call, are no call.
    assert extract_rating("Consensus rating: Buy\nTrader's rating: Sell") is None


def test_trader_proposal_drops_unusable_prices_instead_of_failing():
    proposal = TraderProposal(
        action="Buy", reasoning="r", entry_price="$1,234.50", stop_loss="15%"
    )
    assert proposal.entry_price == 1234.5
    assert proposal.stop_loss is None
    assert (
        TraderProposal(action="Hold", reasoning="r", entry_price="150-160").entry_price
        is None
    )
    assert "FINAL TRANSACTION PROPOSAL: **BUY**" in render_trader_proposal(proposal)


def test_pm_decision_render_round_trips_rating():
    decision = PortfolioDecision(
        rating=PortfolioRating.UNDERWEIGHT, executive_summary="s", investment_thesis="t"
    )
    assert extract_rating(render_pm_decision(decision)) == "Underweight"
    assert TraderAction("Sell") is TraderAction.SELL


class _Structured:
    def __init__(self, result=None, error=None):
        self.result, self.error = result, error

    def invoke(self, prompt):
        if self.error:
            raise self.error
        return self.result


class _NoStructuredLLM:
    def with_structured_output(self, schema):
        raise NotImplementedError


def test_structured_invocation_falls_back_to_none():
    assert bind_structured(_NoStructuredLLM(), PortfolioDecision, "PM") is None
    assert invoke_structured(None, "p", "PM") is None
    assert (
        invoke_structured(_Structured(error=ValueError("bad json")), "p", "PM") is None
    )
    assert invoke_structured(_Structured(result=None), "p", "PM") is None
    ok = PortfolioDecision(rating="Hold", executive_summary="s", investment_thesis="t")
    assert invoke_structured(_Structured(result=ok), "p", "PM") is ok
