from datetime import UTC, datetime

import pytest

from test_research_backtest import add_spy
from test_research_graph import scripted_pair
from test_research_service import _Ticker, make_service
from trading_platform_api.research.service import ResearchSetup
from trading_platform_api.core.models import CaseReview, StrategyParameterChange
from trading_platform_api.ops.agent_os import AgentOS
from trading_platform_api.broker.gateway import MockRobinhoodGateway
from trading_platform_api.data.vendors.yahoo_research import YahooResearchVendor
from trading_platform_api.core.models import (
    Agent,
    AgentRole,
    AgentTask,
    DecisionOutcome,
    EvalRunStatus,
    GoldenCaseStatus,
    OrderProposal,
    OrderSide,
    OrderType,
    ProposalStatus,
    ResearchDocument,
    ResearchRun,
    ResearchRunStatus,
)
from trading_platform_api.trading.orders import OrderWorkflow
from trading_platform_api.strategies.parameter_governance import (
    ParameterGovernanceService,
)
from trading_platform_api.research.evals.backtest import (
    BacktestGrid,
    run_research_backtest,
)
from trading_platform_api.research.bridge.plan import STRATEGY_ID
from trading_platform_api.research.evals.golden import (
    MiningPlan,
    classify,
    mine_golden_cases,
    review_case,
)
from trading_platform_api.research.evals.golden_eval import (
    approval_view,
    compare_evals,
    replay_tools,
    run_golden_eval,
)
from trading_platform_api.research.llm.factory import LLMSettings
from trading_platform_api.research.service import ResearchService
from trading_platform_api.trading.risk import RiskEngine
from trading_platform_api.core.sqlite_store import SQLiteStore
from trading_platform_api.core.store import InMemoryStore, document_id
from trading_platform_api.ops.worker import build_default_worker
from builders import REQUIRED, with_defaults


def settled(store, symbol, trade_date, **fields):
    f = with_defaults({"rating": REQUIRED, "alpha": REQUIRED}, fields)
    rating, alpha = f.rating, f.alpha
    run = store.save_research_run(
        ResearchRun(
            symbol=symbol,
            trade_date=trade_date,
            rating=rating,
            status=ResearchRunStatus.COMPLETED,
            instrument_context=f"{symbol} frozen context",
        )
    )
    store.save_decision_outcome(
        DecisionOutcome(
            research_run_id=run.id,
            symbol=symbol,
            trade_date=trade_date,
            rating=rating,
            benchmark="SPY",
            holding_days=5,
            raw_return=alpha,
            benchmark_return=0.0,
            alpha_return=alpha,
            resolution_date=trade_date,
        )
    )
    return run


def seeded(store):
    """A rising AAPL with stored news, and one decision of each kind plus noise."""
    service = make_service(store)
    store.save_research_documents(
        [
            ResearchDocument(
                id=document_id("news", "AAPL", "news-1"),
                kind="news",
                symbol="AAPL",
                title="Apple ships a thing",
                body="Revenue rose 12%.",
                published_at=datetime(2024, 11, 20, tzinfo=UTC),
            ),
            ResearchDocument(
                id=document_id("news", "AAPL", "news-later"),
                kind="news",
                symbol="AAPL",
                title="Published after the case date",
                published_at=datetime(2025, 1, 20, tzinfo=UTC),
            ),
        ]
    )
    win = settled(store, "AAPL", "2024-12-02", rating="Overweight", alpha=0.06)
    loss = settled(store, "AAPL", "2024-12-09", rating="Buy", alpha=-0.04)
    missed = settled(store, "AAPL", "2024-12-16", rating="Hold", alpha=0.05)
    settled(store, "AAPL", "2024-12-23", rating="Buy", alpha=0.001)  # noise
    return service, win, loss, missed


def test_classify_selects_wins_losses_and_missed_moves():
    assert classify("Buy", {"alpha_return": 0.05}, 0.02) == ("clear_win", 0.05)
    assert classify("Underweight", {"alpha_return": 0.05}, 0.02) == ("clear_loss", 0.05)
    assert classify("Sell", {"alpha_return": -0.03}, 0.02) == ("clear_win", 0.03)
    assert classify("Hold", {"alpha_return": -0.04}, 0.02) == ("disagreement", 0.04)
    assert classify("Buy", {"alpha_return": 0.01}, 0.02) is None
    assert classify("Buy", {"realized_gain": -12.0}, 0.02) == ("clear_loss", 0.02)


@pytest.mark.parametrize("store_kind", ["memory", "sqlite"])
def test_miner_freezes_inputs_and_skips_noise_and_known_runs(store_kind, tmp_path):
    store = (
        InMemoryStore() if store_kind == "memory" else SQLiteStore(tmp_path / "g.db")
    )
    _, win, loss, missed = seeded(store)

    result = mine_golden_cases(store)
    assert result["added"] == 3
    assert result["by_selection"] == {
        "costly_loss": 0,
        "clear_win": 1,
        "clear_loss": 1,
        "disagreement": 1,
    }
    assert result["skipped"]["noise"] == 1
    cases = {c.research_run_id: c for c in store.list_golden_cases()}
    assert {
        cases[win.id].selection,
        cases[loss.id].selection,
        cases[missed.id].selection,
    } == {"clear_win", "clear_loss", "disagreement"}
    case = cases[win.id]
    assert (
        case.status == GoldenCaseStatus.CANDIDATE
        and case.outcome["alpha_return"] == 0.06
    )
    assert case.instrument_context == "AAPL frozen context"
    assert (
        case.input_summary["last_bar"] <= "2024-12-02"
        and case.input_summary["bar_count"] > 100
    )
    assert [d["title"] for d in case.inputs["documents"]] == [
        "Apple ships a thing"
    ]  # nothing after the date

    again = mine_golden_cases(store)
    assert again["added"] == 0 and again["skipped"]["already_considered"] == 3


def test_miner_includes_realized_broker_trades():
    store = InMemoryStore()
    make_service(store)
    run = store.save_research_run(
        ResearchRun(
            symbol="AAPL",
            trade_date="2024-12-02",
            rating="Buy",
            status=ResearchRunStatus.COMPLETED,
            proposal_id="proposal_1",
        )
    )
    store.add_proposal(
        OrderProposal(
            id="proposal_1",
            agent_id="a",
            symbol="AAPL",
            side=OrderSide.BUY,
            quantity=10,
            order_type=OrderType.LIMIT,
            limit_price=100.0,
            strategy_id=STRATEGY_ID,
            status=ProposalStatus.FILLED,
            created_at=datetime(2024, 12, 2, 15, tzinfo=UTC),
        )
    )
    store.audit(
        "realized_results_recorded",
        supported=True,
        start="2024-12-01",
        end="2024-12-31",
        trades=[
            {
                "symbol": "AAPL",
                "strategy_id": STRATEGY_ID,
                "date": "2024-12-10",
                "realized_gain": -50.0,
            }
        ],
    )

    result = mine_golden_cases(store)
    assert result["by_selection"]["clear_loss"] == 1
    case = store.list_golden_cases()[0]
    assert case.research_run_id == run.id and case.sources == ["broker_trade"]
    assert (
        case.outcome["realized_gain"] == -50.0
        and case.outcome["realized_return"] == -0.05
    )


def test_review_moves_cases_in_and_out_of_the_set():
    store = InMemoryStore()
    seeded(store)
    mine_golden_cases(store)
    first, second, _ = store.list_golden_cases()
    review_case(store, first.id, CaseReview(approve=True, reviewed_by="op"))
    review_case(store, second.id, CaseReview(approve=False, note="earnings gap"))
    assert [c.id for c in store.list_golden_cases(status="approved")] == [first.id]
    assert store.get_golden_case(second.id).review_note == "earnings gap"
    with pytest.raises(ValueError, match="not found"):
        review_case(store, "golden_missing", CaseReview(approve=True))


def offline_service(store):
    """A service whose live vendors all fail, with no stored bars of its own."""

    class Broken(YahooResearchVendor):
        def __getattribute__(self, name):
            if name in {
                "news",
                "fundamentals",
                "statement",
                "global_news",
                "news_articles",
            }:
                raise AssertionError(f"replay called the live vendor: {name}")
            return super().__getattribute__(name)

    return ResearchService(
        store,
        ResearchSetup(
            llm_factory=scripted_pair,
            settings=LLMSettings(provider="scripted"),
            research_vendor=Broken(
                ticker_factory=lambda s: _Ticker(), search=lambda q, n: []
            ),
            profile_lookup=lambda s: (_ for _ in ()).throw(
                AssertionError("identity looked up")
            ),
        ),
    )


def approved_set():
    source = InMemoryStore()
    seeded(source)
    mine_golden_cases(source)
    target = InMemoryStore()
    for case in source.list_golden_cases():
        target.save_golden_case(case)
        review_case(target, case.id, CaseReview(approve=True))
    return target


def test_eval_replays_only_frozen_data_and_scores_against_outcomes():
    store = approved_set()
    service = offline_service(store)
    record = run_golden_eval(service, label="baseline")

    assert record.status == EvalRunStatus.COMPLETED and record.label == "baseline"
    metrics = record.metrics
    assert metrics["case_count"] == 3 and metrics["failed_count"] == 0, record.cases
    # The scripted graph rates everything Overweight: right on the win and the missed
    # rally, wrong on the loss.
    assert metrics["hit_rate"] == pytest.approx(2 / 3)
    assert metrics["original_hit_rate"] == 0.5
    assert metrics["by_rating"]["Overweight"]["count"] == 3
    assert metrics["gate_pass_rate"] is not None and metrics["total_tokens"] >= 0
    runs = [store.get_research_run(r["research_run_id"]) for r in record.cases]
    assert all(r.agent_id == f"eval:{record.id}" for r in runs)
    assert all(
        r.instrument_context == "AAPL frozen context" and r.past_context == ""
        for r in runs
    )
    assert any(
        "Daily OHLCV" in e["text"] or "snapshot" in e["text"]
        for r in runs
        for e in r.evidence
    )
    # Replays are not settled into decision memory, mined, or proposed.
    assert service.memory.pending_runs() == []
    assert mine_golden_cases(store)["added"] == 0
    with pytest.raises(ValueError, match="eval replay"):
        from trading_platform_api.research.bridge.service import ResearchBridgeService

        ResearchBridgeService(
            OrderWorkflow(store, RiskEngine(), MockRobinhoodGateway())
        ).propose(runs[0].id, agent_id="a")


def test_replay_tools_never_fetch():
    store = approved_set()
    case = store.list_golden_cases()[0]
    tools = {t.name: t for t in replay_tools(case)["news"]}
    text = tools["get_global_news"].invoke(
        {"curr_date": case.trade_date, "trade_date": case.trade_date}
    )
    assert "unavailable" in text


def test_eval_needs_approved_cases():
    with pytest.raises(ValueError, match="no approved golden cases"):
        run_golden_eval(offline_service(InMemoryStore()))


def test_change_is_approved_only_with_its_eval_and_shows_the_active_one():
    store = approved_set()
    service = offline_service(store)
    governance = ParameterGovernanceService(store)
    baseline = run_golden_eval(service)
    change = governance.propose(
        StrategyParameterChange(
            strategy_id=STRATEGY_ID, proposed_parameters={"max_debate_rounds": 2}
        )
    )

    view = approval_view(store, change)
    assert (
        view["ready_to_approve"] is False
        and view["active_eval"]["eval_id"] == baseline.id
    )
    with pytest.raises(ValueError, match="golden-set eval"):
        governance.approve(change.id)

    agent = AgentOS(store).register_agent(
        Agent(name="op", role=AgentRole.MARKET_RESEARCH)
    )
    worker = build_default_worker(
        store,
        OrderWorkflow(store, RiskEngine(), MockRobinhoodGateway()),
        research=service,
    )
    AgentOS(store).create_task(
        AgentTask(
            agent_id=agent.id, kind="research.eval", payload={"change_id": change.id}
        )
    )
    assert worker.run_once().succeeded == 1
    evaluated = store.get_parameter_change(change.id)
    eval_id = evaluated.evidence["eval_run_id"]
    assert store.get_eval_run(eval_id).parameters == {"max_debate_rounds": 2}

    view = approval_view(store, evaluated)
    assert view["ready_to_approve"] and view["change_eval"]["eval_id"] == eval_id
    assert view["comparison"]["shared_case_count"] == 3
    approved = governance.approve(change.id)
    assert approved.approved_snapshot_id
    # The eval the change was approved on is the new snapshot's baseline.
    assert approval_view(store, approved)["active_eval"]["eval_id"] == eval_id


def test_eval_with_other_parameters_does_not_count_for_a_change():
    store = approved_set()
    service = offline_service(store)
    governance = ParameterGovernanceService(store)
    change = governance.propose(
        StrategyParameterChange(
            strategy_id=STRATEGY_ID, proposed_parameters={"max_debate_rounds": 2}
        )
    )
    other = run_golden_eval(service, parameters={"max_debate_rounds": 3})
    change.evidence = {"eval_run_id": other.id}
    store.save_parameter_change(change)
    with pytest.raises(ValueError, match="different parameters"):
        governance.approve(change.id)
    with pytest.raises(ValueError, match="not both"):
        run_golden_eval(service, parameters={}, change_id=change.id)


def test_compare_lines_up_cases():
    store = approved_set()
    service = offline_service(store)
    a = run_golden_eval(service)
    b = run_golden_eval(service, parameters={"analysts": ["market"]})
    result = compare_evals(a, b)
    assert result["shared_case_count"] == 3 and len(result["rows"]) == 3
    assert result["delta"]["hit_rate"] == 0
    row = result["rows"][0]
    assert row["base"]["rating"] == row["candidate"]["rating"] == "Overweight"
    assert row["changed"] is False


def test_mine_worker_task():
    store = InMemoryStore()
    service, *_ = seeded(store)
    agent = AgentOS(store).register_agent(
        Agent(name="op", role=AgentRole.MARKET_RESEARCH)
    )
    worker = build_default_worker(
        store,
        OrderWorkflow(store, RiskEngine(), MockRobinhoodGateway()),
        research=service,
    )
    AgentOS(store).create_task(
        AgentTask(
            agent_id=agent.id,
            kind="research.mine_golden_cases",
            payload={"threshold": 0.03, "per_selection": 1},
        )
    )
    assert worker.run_once().succeeded == 1
    result = store.list_tasks(status="completed")[0].result
    assert result["added"] == 3 and result["threshold"] == 0.03


def test_backtest_decisions_become_candidates():
    store = InMemoryStore()
    service = make_service(store)
    add_spy(store)
    run_research_backtest(
        service, BacktestGrid(["AAPL"], "2024-12-02", "2024-12-13", every_n_days=7)
    )
    assert (
        mine_golden_cases(store, MiningPlan(threshold=0.001))["by_selection"][
            "clear_win"
        ]
        == 2
    )


def test_an_eval_with_failed_cases_does_not_count_for_a_change():
    store = approved_set()
    service = offline_service(store)
    governance = ParameterGovernanceService(store)
    change = governance.propose(
        StrategyParameterChange(
            strategy_id=STRATEGY_ID, proposed_parameters={"max_debate_rounds": 2}
        )
    )

    class Failing:
        def analyze(self, *args, **kwargs):
            raise RuntimeError("model not found")

    service.replica = lambda: Failing()
    record = run_golden_eval(service, change_id=change.id)
    assert record.status == EvalRunStatus.COMPLETED
    assert (
        record.metrics["completed_count"] == 0 and record.metrics["failed_count"] == 3
    )
    with pytest.raises(ValueError, match="failed case"):
        governance.approve(change.id)


def test_eval_models_do_not_reach_the_shared_service():
    store = approved_set()
    service = offline_service(store)
    record = run_golden_eval(service, parameters={"deep_model": "other-model"})
    run = store.get_research_run(record.cases[0]["research_run_id"])
    assert run.deep_model == "other-model"
    assert service.settings.deep_model != "other-model" and service._llms is None


def test_research_runs_route_leaves_out_eval_runs(tmp_path, monkeypatch):
    import importlib

    from fastapi.testclient import TestClient

    monkeypatch.setenv("TRADING_PLATFORM_DB_PATH", str(tmp_path / "api.db"))
    import trading_platform_api.api.wiring as wiring
    from trading_platform_api.main import app

    wiring = importlib.reload(wiring)
    wiring.repository.save_research_run(
        ResearchRun(symbol="AAPL", trade_date="2024-12-02")
    )
    wiring.repository.save_research_run(
        ResearchRun(symbol="AAPL", trade_date="2024-12-02", agent_id="eval:eval_1")
    )
    client = TestClient(app)
    assert len(client.get("/research/runs").json()["runs"]) == 1
    assert len(client.get("/research/runs?include_evals=true").json()["runs"]) == 2
