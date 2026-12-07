"""Agent credit, M.2: analyst leans read from the reports and scored like ratings."""

import pytest

from test_agent_credit import add_run, service
from trading_platform_api.core.models import ResearchRun
from trading_platform_api.research.graph.agents.fundamentals_analyst import (
    create_fundamentals_analyst,
)
from trading_platform_api.research.credit.ledger import calls
from trading_platform_api.research.credit.leans import (
    LEAN_INSTRUCTION,
    missing_leans,
    parse_lean,
    run_leans,
)
from trading_platform_api.research.graph.schemas import (
    SentimentReport,
    render_sentiment_report,
)
from trading_platform_api.research.service import ResearchService
from trading_platform_api.core.store import InMemoryStore


@pytest.mark.parametrize(
    "text, expected",
    [
        (
            "**Lean:** Bullish (Confidence: High)\n\nReport...",
            ("Bullish", "high", "Buy"),
        ),
        (
            "Lean: bearish (confidence: medium)\nmore",
            ("Bearish", "medium", "Underweight"),
        ),
        ("\n\n**Lean**: Neutral (Confidence: Low)", ("Neutral", "low", "Hold")),
        ("**Lean:** Bearish — Confidence: High", ("Bearish", "high", "Sell")),
        ("＊＊Lean：＊＊ Bullish (Confidence： Low)", ("Bullish", "low", "Overweight")),
    ],
)
def test_leans_are_read_from_the_opening_line(text, expected):
    lean = parse_lean("market_report", text)
    assert (lean["direction"], lean["confidence"], lean["rating"]) == expected


def test_a_lean_quoted_deep_in_the_report_is_not_the_analysts():
    text = "Intro\nSecond\nThird\nFourth\nFifth\n**Lean:** Bullish (Confidence: High)"
    assert parse_lean("news_report", text) is None
    assert parse_lean("news_report", "") is None
    assert parse_lean("news_report", "**Lean:** Up (Confidence: High)") is None


@pytest.mark.parametrize(
    "band, confidence, rating",
    [
        ("Bullish", "high", "Buy"),
        ("Mildly Bullish", "high", "Overweight"),
        ("Mixed", "medium", "Hold"),
        ("Bearish", "low", "Underweight"),
    ],
)
def test_the_sentiment_lean_comes_from_its_header(band, confidence, rating):
    text = render_sentiment_report(
        SentimentReport(
            overall_band=band, overall_score=5, confidence=confidence, narrative="n"
        )
    )
    assert parse_lean("sentiment_report", text)["rating"] == rating


def test_run_leans_skips_reports_without_one():
    leans = run_leans(
        {
            "market_report": "**Lean:** Bullish (Confidence: High)\nbody",
            "news_report": "no lean here",
        }
    )
    assert set(leans) == {"market_report"}


def test_the_service_stores_leans_on_the_run():
    run = ResearchRun(symbol="AAPL", trade_date="2026-06-01")
    ResearchService._fill(
        run,
        {
            "market_report": "**Lean:** Bearish (Confidence: Medium)\nbody",
            "final_trade_decision": "Rating: Hold",
        },
    )
    assert run.analyst_leans == {
        "market_report": {
            "direction": "Bearish",
            "confidence": "medium",
            "rating": "Underweight",
        }
    }


def test_analysts_earn_credit_from_their_leans():
    store = InMemoryStore()
    run = add_run(store, "2026-06-01", alpha=0.03)
    run.analyst_leans = {
        "market_report": {
            "direction": "Bullish",
            "confidence": "high",
            "rating": "Buy",
        },
        "news_report": {
            "direction": "Bearish",
            "confidence": "low",
            "rating": "Underweight",
        },
    }
    store.save_research_run(run)
    assert calls(run)["market_analyst"] == "Buy"
    service(store).post_pending()
    entries = {e.role: e for e in store.list_credit_entries()}
    assert entries["market_analyst"].key == "market_analyst|research|quick-1|v1"
    assert entries["market_analyst"].points > 0 > entries["news_analyst"].points


def test_the_analyst_prompt_asks_for_a_lean():
    from trading_platform_api.research.llm.scripted import ScriptedChatModel

    llm = ScriptedChatModel(
        responder=lambda messages, tools: "**Lean:** Neutral (Confidence: Low)"
    )
    node = create_fundamentals_analyst(llm, [])
    node(
        {
            "trade_date": "2026-06-01",
            "messages": [("human", "AAPL")],
            "company_of_interest": "AAPL",
        }
    )
    prompt = llm.calls[-1]["prompt"]
    assert "**Lean:** Bullish | Neutral | Bearish" in prompt
    assert LEAN_INSTRUCTION.strip().splitlines()[0] in prompt


@pytest.mark.parametrize(
    "line",
    [
        "**Lean:** Bullish | Neutral | Bearish (Confidence: Low | Medium | High)",
        "**Lean:** Bullish or Bearish (Confidence: High)",
        "**Lean:** Bearish (Confidence: Low / High)",
    ],
)
def test_the_template_copied_back_is_not_a_lean(line):
    assert parse_lean("market_report", line) is None


def test_words_after_the_confidence_dont_make_a_lean_ambiguous():
    lean = parse_lean(
        "market_report", "**Lean:** Bearish (Confidence: High), despite bullish news"
    )
    assert lean["rating"] == "Sell"


def test_the_free_text_sentiment_fields_give_a_lean():
    text = "Sentiment for AAPL\n\n- **overall_band**: Mildly Bearish\n- overall_score: 4\n- **confidence**: high\n\nNarrative"
    assert parse_lean("sentiment_report", text)["rating"] == "Underweight"


def test_a_report_that_cant_be_read_has_no_lean_and_fails_nothing():
    leans = run_leans(
        {
            "market_report": [{"type": "text", "text": "**Lean:** Bullish"}],
            "news_report": "**Lean:** Bullish (Confidence: High)",
        }
    )
    assert set(leans) == {"news_report"}
    assert missing_leans({"market_report": "body", "news_report": "x"}, leans) == [
        "market_report"
    ]
