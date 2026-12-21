from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from trading_platform_api.core.store import InMemoryStore
from trading_platform_api.core.models import (
    AutomationState,
    AgentTask,
    LoopReport,
    EvalRun,
)
from trading_platform_api.ops import retrospective as retro
from trading_platform_api.research.evals.golden_eval import _attach


def test_clamp_and_risk():
    assert retro.bounded(
        {},
        {"credit_mode": "size", "max_tool_rounds": 100, "evidence_min_cited_share": -1},
    ) == {"max_tool_rounds": 20, "evidence_min_cited_share": 0}
    assert not retro.conservative({"credit_mode": "prompt"}, {})
    assert not retro.conservative({}, {"max_tool_rounds": 2})
    assert retro.conservative({}, {"target_notional": 500})


@pytest.mark.parametrize(
    "size,alpha,expected",
    [(500, 0.2, "applied"), (500, -1, "pending"), (2000, 0.2, "pending")],
)
def test_decision(monkeypatch, size, alpha, expected):
    store = InMemoryStore()
    store.save_automation(AutomationState(level="propose"))

    def replay(service, change_id=None, label=""):
        change = store.get_parameter_change(change_id)
        run = store.save_eval_run(
            EvalRun(
                status="completed",
                case_ids=["case"],
                change_id=change_id,
                parameters=change.proposed_parameters if change else {},
                metrics={
                    "completed_count": 1,
                    "data_cases": {"passed": True},
                    "mean_directional_alpha": alpha if change else 0.1,
                },
            )
        )
        if change:
            _attach(store, change, run)
        return run

    monkeypatch.setattr(retro, "run_golden_eval", replay)
    result = retro.decide(
        SimpleNamespace(store=store),
        {"target_notional": size},
        LoopReport(day=date.today(), data={}),
    )
    assert result["status"] == expected
    assert bool(retro.active_research_parameters(store)[0]) == (expected == "applied")


def test_weekly_gate_and_idempotence():
    store = InMemoryStore()
    store.audit("automation_demoted", breakers=["drawdown"])
    service = Mock(store=store, memory=None)
    service._run_guard.return_value.total_tokens = 10
    service.llms.quick.invoke.return_value.content = '{"explanations":["Lost $99999"]}'
    task = AgentTask(agent_id="scheduler", kind="retro.weekly")
    report = retro.weekly(service, task, None)
    assert "explanation" not in report["cases"][0]
    assert retro.weekly(service, task, None) == report
    assert service.llms.quick.invoke.call_count == 1
