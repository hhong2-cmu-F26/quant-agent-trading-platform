from datetime import date, timedelta
from types import SimpleNamespace
import pytest

from test_backtest import bars
from test_research_pipeline import build
from trading_platform_api.core.models import (
    OrderProposalCreate,
    ResearchDocument,
    PortfolioPosition,
    BacktestRecord,
)
from trading_platform_api.core.market_data import DataQualityChecker
from trading_platform_api.core.store import InMemoryStore, PublishedWindow
from trading_platform_api.strategies.backtest import (
    MomentumBacktestEngine,
    MomentumBacktestConfig,
    backtest_record_from_result,
)
from trading_platform_api.strategies.scoring import StrategyScorer
from trading_platform_api.strategies.validation import proven
from trading_platform_api.research.tools.evidence import EvidenceLedger, check_claims
from trading_platform_api.research.tools.market_tools import MarketDataToolkit
from trading_platform_api.research.evals.data_cases import CASES, evaluate
from trading_platform_api.research.evals.golden_eval import _require_complete
from trading_platform_api.data.availability import document_fields
from trading_platform_api.ops.risk_context import drawdowns, contributions, regime
from trading_platform_api.broker.capabilities import ROBINHOOD
from trading_platform_api.broker.mcp.check import compare


def test_next_open_train_only_and_scorecard():
    config = MomentumBacktestConfig(lookback=5, min_momentum=0.01)
    engine = MomentumBacktestEngine(config)
    prices = bars(count=70)
    result = engine.run(prices)
    assert result.trades[0].timestamp == prices[5].timestamp
    assert result.trades[0].price == pytest.approx(prices[4].close * 1.002, abs=0.005)
    before = result.validation
    assert before["walk_forward"]["total"] == 3
    assert before["sharpe_95"][0] > 0 and 0 < before["permutation_p"] <= 1
    assert engine.run(prices).validation == before
    prices[5].close = 50
    prices[-1].close = 1
    changed = engine.run(prices)
    assert changed.trades[0] == result.trades[0]
    assert (
        changed.validation["walk_forward"]["folds"][0]
        == before["walk_forward"]["folds"][0]
    )
    card = StrategyScorer().score([backtest_record_from_result(result, config)])[0]
    assert card.validation == before and "bar.close" in " ".join(card.warnings)
    assert card.validation_status == "unproven"
    before = {**before, "round_trips": 5, "limitations": [], "permutation_p": 0.05}
    assert proven(before)
    assert not proven({**before, "permutation_p": 0.051})
    assert not proven({**before, "sharpe_95": [0, 0.2]})
    assert not proven({**before, "walk_forward": {"folds": []}})
    old = StrategyScorer().score([BacktestRecord(symbol="AAA", strategy_id="old")])[0]
    assert old.validation_status == "unproven" and old.warnings


def test_split_window_missing_and_publication():
    store = InMemoryStore()
    prices = bars(count=5)
    for bar in prices:
        bar.price_basis = "as_traded"
    prices[2].split_ratio = 2
    store.save_price_bars(prices)
    frame = MarketDataToolkit(store).frame("AAPL", "2026-01-02", "2026-01-03")
    assert frame["Close"].tolist() == [50.5, 102]
    assert frame["Volume"].tolist() == [2000000, 1000000]
    assert MarketDataToolkit(store).frame("AAPL", "2026-01-01", "2026-01-02")[
        "Close"
    ].tolist() == [100, 101]
    assert "missing_interval" in {
        x.code for x in DataQualityChecker().check(prices[:2] + prices[3:]).issues
    }
    stamp = prices[2].timestamp
    filing = ResearchDocument(
        id="f",
        kind="filing",
        symbol="AAPL",
        published_at=stamp,
        availability_status="verified",
    )
    store.save_research_documents([filing])
    assert not store.list_research_documents(
        "AAPL", "filing", PublishedWindow(as_of=stamp - timedelta(seconds=1))
    )
    assert store.list_research_documents("AAPL", "filing", PublishedWindow(as_of=stamp))
    assert document_fields(filing)["document.body"]["status"] == "verified"


def test_data_probes_reject_wrong_units_and_block_approval():
    from trading_platform_api.core.models import EvalRunStatus
    from trading_platform_api.research.llm.scripted import ScriptedChatModel

    _, _, _, service, _ = build()
    model = ScriptedChatModel(
        structured_responder=lambda *_: {"answers": [2, 30, 3, 350, 5, 1, 1, 54]}
    )
    service._llms = SimpleNamespace(deep=model)
    result = evaluate(service)
    assert len(result["cases"]) == len(CASES) == 8
    assert {k for k, v in result["cases"].items() if not v["passed"]} == {
        "shares",
        "fx",
    }
    record = SimpleNamespace(
        id="bad",
        case_ids=["a"],
        status=EvalRunStatus.COMPLETED,
        metrics={"completed_count": 1, "data_cases": result},
    )
    with pytest.raises(ValueError, match="market data"):
        _require_complete(record, None)


@pytest.mark.parametrize("field", ["executive_summary", "investment_thesis"])
def test_narrative_evidence(field):
    ledger = EvidenceLedger()
    eid = ledger.add("price", {}, "Close 123.456 on 2025-01-10")
    claims = [{"text": "Close 123.46", "evidence": [eid]}]
    gate = check_claims(claims, ledger, decision={field: "Close 123.46 on 2025-01-10"})
    assert gate["passed"] and gate["cited_share"] == 1
    gate = check_claims(claims, ledger, decision={field: "Target 999.99 on 2025-01-11"})
    assert not gate["passed"] and not gate["narrative"][field]["ok"]


def test_risk_context():
    start = date(2025, 1, 1)
    episodes = drawdowns(
        {start + timedelta(days=i): v for i, v in enumerate([100, 80, 100, 90])}
    )
    assert episodes[0]["recovery"] is None and episodes[1]["duration_days"] == 2
    assert episodes[1]["depth"] == pytest.approx(0.2)
    series = {
        "A": ({i: i for i in range(40)}, 10),
        "B": ({i: -i for i in range(40)}, 5),
    }
    positions = [PortfolioPosition(symbol=k, quantity=1) for k in series]
    assert contributions(series, positions) == pytest.approx({"A": 2, "B": -1})
    series["B"][0].update({i: i for i in range(20, 40)})
    assert regime(series, {"A", "B"})["converging"]
    assert regime(series, {"A"})["converging"] is None


def test_refuse_before_review_and_check_protective_tools():
    store, wf, _, _, agent = build()
    for instrument in ("option", "cn_equity", "future"):
        with pytest.raises(ValueError, match="unsupported"):
            wf.create_proposal(
                OrderProposalCreate(
                    agent_id=agent.id,
                    symbol="AAPL",
                    quantity=1,
                    side="buy",
                    instrument=instrument,
                )
            )
    assert not store.list_proposals()
    missing, _ = compare(
        [x for x in ROBINHOOD.required_tools if x != "place_advanced_order"]
    )
    assert missing == ["place_advanced_order"]


def test_research_permutation_ties_and_date_weighting():
    from trading_platform_api.strategies.validation import decisions

    rows = [
        SimpleNamespace(symbol=s, trade_date=d, rating="Buy", alpha_return=r)
        for s, d, r in [("A", 1, 0.1), ("A", 2, -0.1), ("B", 1, 0.2), ("B", 2, 0)]
    ]
    assert decisions(rows)["permutation_p"] == 1
    # A day-one buy and day-two hold. Day two has half the observations.
    rows.pop()
    rows[1].rating = "Hold"
    rows[1].alpha_return = 0.08
    assert decisions(rows)["permutation_p"] == 1


def test_crossed_inline_sources():
    ledger = EvidenceLedger()
    ledger.add("close", {}, "Close 200")
    ledger.add("target", {}, "Target 100")
    claims = [{"text": "Close 200", "evidence": ["E1"]}]
    assert not check_claims(
        claims,
        ledger,
        decision={"investment_thesis": "[E1] Close 100, [E2] Target 200."},
    )["passed"]
    for separator in (". ", ", "):
        bad = "Close 100 [E1]" + separator + "Target 200 [E2]."
        assert not check_claims(claims, ledger, decision={"investment_thesis": bad})[
            "passed"
        ]


def test_bad_latest_mark():
    from trading_platform_api.ops.risk_context import history

    store = InMemoryStore()
    prices = bars(count=6)
    prices[-1].close = 0
    store.save_price_bars(prices)
    series = {"AAPL": history(store, "AAPL", prices[-1].timestamp.date())}
    assert contributions(series, [PortfolioPosition(symbol="AAPL", quantity=2)]) == {}
