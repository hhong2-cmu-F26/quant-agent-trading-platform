from datetime import UTC, datetime, timedelta

import pytest

from test_research_golden import approved_set, offline_service
from test_research_graph import scripted_pair
from test_research_service import make_service
from trading_platform_api.research.service import RunOptions
from trading_platform_api.research.planner import PlanRequest
from trading_platform_api.core.models import StrategyParameterChange
from trading_platform_api.core.models import EvalRun, EvalRunStatus, ResearchDocument
from trading_platform_api.strategies.parameter_governance import (
    ParameterGovernanceService,
)
from trading_platform_api.research.bridge.plan import STRATEGY_ID
from trading_platform_api.research.evals.golden_eval import (
    approval_view,
    beats_fixed,
    run_golden_eval,
)
from trading_platform_api.research.graph.build import ResearchGraphConfig
from trading_platform_api.research.parameters import validate_research_parameters
from trading_platform_api.research.planner import brief, plan_analysts
from trading_platform_api.research.llm.scripted import ScriptedChatModel
from trading_platform_api.core.store import InMemoryStore, document_id

APPROVED = ResearchGraphConfig(
    analysts=("market", "social", "news", "fundamentals"), max_tool_rounds=4
)


def planner(plan):
    return ScriptedChatModel(
        structured_responder=lambda schema, prompt: (
            plan if schema.__name__ == "AnalystPlan" else None
        )
    )


def planned_pair(plan):
    """The scripted research models, with a quick model that also plans analysts."""
    llms = scripted_pair()
    research = llms.quick.structured_responder
    llms.quick.structured_responder = lambda schema, prompt: (
        plan if schema.__name__ == "AnalystPlan" else research(schema, prompt)
    )
    return llms


def test_validation_accepts_only_known_selection_modes():
    assert validate_research_parameters({"analyst_selection": " Dynamic "}) == {
        "analyst_selection": "dynamic"
    }
    with pytest.raises(ValueError, match="analyst_selection"):
        validate_research_parameters({"analyst_selection": "smart"})


def test_plan_only_narrows_the_approved_setup():
    config, record = plan_analysts(
        planner(
            {
                "analysts": ["fundamentals", "options", "news"],
                "max_tool_rounds": 99,
                "reason": "earnings week",
            }
        ),
        InMemoryStore(),
        PlanRequest("AAPL", "2024-06-10", APPROVED),
    )
    # Approved order kept, unknown analysts dropped, rounds capped.
    assert config.analysts == ("news", "fundamentals")
    assert config.max_tool_rounds == 4
    assert record["dropped"] == ["options"] and record["reason"] == "earnings week"
    assert record["approved_analysts"] == list(APPROVED.analysts)
    assert record["error"] is None


@pytest.mark.parametrize(
    "plan, error",
    [
        (None, "no plan"),
        ({"analysts": ["options"], "max_tool_rounds": 2, "reason": "x"}, "no approved"),
    ],
)
def test_a_failed_or_empty_plan_keeps_the_approved_setup(plan, error):
    config, record = plan_analysts(
        planner(plan), InMemoryStore(), PlanRequest("AAPL", "2024-06-10", APPROVED)
    )
    assert config == APPROVED
    assert error in record["error"]


def test_brief_reads_only_what_was_known_on_the_trade_date():
    store = InMemoryStore()
    make_service(store)  # stores 220 daily AAPL bars from 2024-06-01
    day = datetime(2024, 6, 20, 15, tzinfo=UTC)
    store.save_research_documents(
        [
            ResearchDocument(
                id=document_id("news", "AAPL", title),
                kind="news",
                symbol="AAPL",
                title=title,
                published_at=published,
            )
            for title, published in (
                ("Apple earnings next week", day),
                ("Old story", day - timedelta(days=30)),
                ("Future story", day + timedelta(days=2)),
            )
        ]
    )
    facts = brief(store, "AAPL", "2024-06-20")
    assert facts["price"]["last_bar"] == "2024-06-20"
    assert facts["price"]["days"] == 19  # bars from 2024-06-01: 20 bars, 19 returns
    assert facts["headlines"] == ["Apple earnings next week"]
    assert facts["news_last_7_days"] == 1


def test_dynamic_runs_record_the_plan_and_narrow_explicit_analysts():
    store = InMemoryStore()
    plan = {"analysts": ["market"], "max_tool_rounds": 1, "reason": "quiet day"}
    service = make_service(store, llms=planned_pair(plan))
    run = service.analyze(
        "AAPL", "2024-06-20", RunOptions(parameters={"analyst_selection": "dynamic"})
    )
    assert run.analysts == ["market"]
    assert run.analyst_plan["reason"] == "quiet day"
    assert run.analyst_plan["max_tool_rounds"] == 1
    assert set(run.reports) == {"market_report"}
    started = [
        e
        for e in store.list_audit_events()
        if e["event_type"] == "research_run_started"
    ]
    assert started[-1]["payload"]["analyst_plan_reason"] == "quiet day"

    # A task's own list is the set the planner narrows.
    explicit = service.analyze(
        "AAPL",
        "2024-06-20",
        RunOptions(
            analysts=["market", "news"], parameters={"analyst_selection": "dynamic"}
        ),
    )
    assert explicit.analysts == ["market"]
    assert explicit.analyst_plan["approved_analysts"] == ["market", "news"]

    fixed = service.analyze("AAPL", "2024-06-20", RunOptions(parameters={}))
    assert fixed.analyst_plan is None and len(fixed.analysts) == 4


def eval_run(case_ids, **metrics):
    return EvalRun(case_ids=case_ids, status=EvalRunStatus.COMPLETED, metrics=metrics)


def test_beats_fixed_needs_more_alpha_and_no_worse_hits_or_gate():
    base = eval_run(
        ["a", "b"], mean_directional_alpha=0.01, hit_rate=0.5, gate_pass_rate=1.0
    )
    better = eval_run(
        ["b", "a"], mean_directional_alpha=0.02, hit_rate=0.5, gate_pass_rate=1.0
    )
    assert beats_fixed(base, better)[0]
    tie = eval_run(
        ["a", "b"], mean_directional_alpha=0.01, hit_rate=1.0, gate_pass_rate=1.0
    )
    assert "not above" in beats_fixed(base, tie)[1]
    fewer_hits = eval_run(
        ["a", "b"], mean_directional_alpha=0.05, hit_rate=0.0, gate_pass_rate=1.0
    )
    assert "hit rate" in beats_fixed(base, fewer_hits)[1]
    other_set = eval_run(
        ["a"], mean_directional_alpha=0.05, hit_rate=1.0, gate_pass_rate=1.0
    )
    assert "different golden sets" in beats_fixed(base, other_set)[1]


def test_dynamic_selection_is_approved_only_if_it_beats_the_fixed_graph():
    store = approved_set()
    service = offline_service(store)
    governance = ParameterGovernanceService(store)
    change = governance.propose(
        StrategyParameterChange(
            strategy_id=STRATEGY_ID,
            proposed_parameters={"analyst_selection": "dynamic"},
        )
    )
    run_golden_eval(service, change_id=change.id)
    change = store.get_parameter_change(change.id)

    # No eval of the fixed graph to compare with yet.
    with pytest.raises(ValueError, match="needs an eval of the active"):
        governance.approve(change.id)

    run_golden_eval(service)
    # The scripted planner can't plan, so the dynamic replay matches the fixed one.
    view = approval_view(store, change)
    assert view["ready_to_approve"] is False and "didn't beat" in view["reason"]
    with pytest.raises(ValueError, match="didn't beat the fixed graph"):
        governance.approve(change.id)
    replays = [
        store.get_research_run(r["research_run_id"])
        for r in store.get_eval_run(change.evidence["eval_run_id"]).cases
    ]
    assert all(r.analyst_plan and r.analyst_plan["error"] for r in replays)


def test_other_changes_need_no_comparison_once_dynamic_is_active():
    store = approved_set()
    service = offline_service(store)
    governance = ParameterGovernanceService(store)
    change = governance.propose(
        StrategyParameterChange(
            strategy_id=STRATEGY_ID,
            proposed_parameters={"analyst_selection": "dynamic"},
        )
    )
    record = run_golden_eval(service, change_id=change.id)
    # Make the dynamic eval clearly better than a fixed baseline on the same cases.
    baseline = run_golden_eval(service)
    baseline.metrics = {**baseline.metrics, "mean_directional_alpha": -1.0}
    store.save_eval_run(baseline)
    record.metrics = {**record.metrics, "mean_directional_alpha": 1.0}
    store.save_eval_run(record)
    assert governance.approve(change.id).approved_snapshot_id

    follow_up = governance.propose(
        StrategyParameterChange(
            strategy_id=STRATEGY_ID,
            proposed_parameters={
                "analyst_selection": "dynamic",
                "max_debate_rounds": 2,
            },
        )
    )
    run_golden_eval(service, change_id=follow_up.id)
    assert governance.approve(follow_up.id).approved_snapshot_id


def test_beats_fixed_refuses_a_baseline_without_alpha():
    base = eval_run(["a"], mean_directional_alpha=None, hit_rate=None)
    worse = eval_run(["a"], mean_directional_alpha=-0.03, hit_rate=0.0)
    assert "fixed eval has no directional alpha" in beats_fixed(base, worse)[1]


def test_planner_tokens_count_when_the_budget_stops_the_run():
    from trading_platform_api.research.llm.budget import (
        PLANNER_USAGE_EVENT,
        BudgetExceeded,
        RunGuard,
        tokens_spent_today,
    )

    store = InMemoryStore()
    plan = {"analysts": ["market"], "max_tool_rounds": 1, "reason": "x"}
    service = make_service(store, llms=planned_pair(plan))

    class Tripping(RunGuard):
        def check(self):
            # The scripted planner reports no usage, so stand in for its call.
            self.input_tokens, self.output_tokens = 300, 40
            self.calls.append({"input_tokens": 300, "output_tokens": 40})
            raise BudgetExceeded("over budget")

    service._run_guard = lambda: Tripping(None, None)
    with pytest.raises(BudgetExceeded):
        service.analyze(
            "AAPL",
            "2024-06-20",
            RunOptions(parameters={"analyst_selection": "dynamic"}),
        )
    assert store.list_research_runs() == []
    [usage] = [
        e for e in store.list_audit_events() if e["event_type"] == PLANNER_USAGE_EVENT
    ]
    assert usage["payload"]["total_tokens"] == 340
    assert tokens_spent_today(store) == 340
