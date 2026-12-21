import pytest

from test_research_bridge_service import setup as bridge_setup
from test_research_graph import scripted_pair
from test_research_service import make_service
from trading_platform_api.core.models import StrategyParameterChange
from trading_platform_api.core.models import EvalRun, EvalRunStatus
from trading_platform_api.strategies.parameter_governance import (
    ParameterGovernanceService,
)
from trading_platform_api.research.bridge.plan import BridgeConfig
from trading_platform_api.research.graph.build import ResearchGraphConfig
from trading_platform_api.research.parameters import (
    active_research_parameters,
    apply_bridge,
    apply_graph,
    validate_research_parameters,
)
from trading_platform_api.core.store import InMemoryStore

RESEARCH = "llm_multi_agent_v1"


def attach_eval(store, change):
    """Record a completed golden-set eval of the change, as research.eval would."""
    record = store.save_eval_run(
        EvalRun(
            parameters=change.proposed_parameters,
            change_id=change.id,
            case_ids=["golden_test"],
            status=EvalRunStatus.COMPLETED,
            metrics={
                "data_cases": {"passed": True},
                "case_count": 1,
                "completed_count": 1,
                "failed_count": 0,
            },
        )
    )
    change.evidence = {**change.evidence, "eval_run_id": record.id}
    store.save_parameter_change(change)
    return record


def approve(store, params):
    service = ParameterGovernanceService(store)
    change = service.propose(
        StrategyParameterChange(
            strategy_id=RESEARCH, proposed_parameters=params, rationale="test"
        )
    )
    attach_eval(store, change)
    return service.approve(change.id).approved_snapshot_id


def test_validation_cleans_known_keys_and_rejects_the_rest():
    cleaned = validate_research_parameters(
        {
            "analysts": "market, news",
            "max_debate_rounds": "2",
            "target_notional": "2500",
            "deep_model": " claude-opus-5-5 ",
        }
    )
    assert cleaned == {
        "analysts": ["market", "news"],
        "max_debate_rounds": 2,
        "target_notional": 2500.0,
        "deep_model": "claude-opus-5-5",
    }
    for bad in (
        {"target_notional_usd": 1},
        {"analysts": ["market", "astrology"]},
        {"analysts": []},
        {"max_debate_rounds": 9},
        {"max_risk_rounds": 1.5},
        {"overweight_fraction": 1.5},
        {"deep_model": ""},
        {"default_max_loss_pct": 20, "max_stop_distance_pct": 10},
    ):
        with pytest.raises(ValueError):
            validate_research_parameters(bad)


def test_research_parameters_need_an_approved_change():
    store = InMemoryStore()
    service = ParameterGovernanceService(store)
    with pytest.raises(ValueError, match="approved change"):
        service.create_snapshot(RESEARCH, {"target_notional": 500}, active=True)
    with pytest.raises(ValueError, match="unknown research parameters"):
        service.propose(
            StrategyParameterChange(
                strategy_id=RESEARCH, proposed_parameters={"min_momentum": 1}
            )
        )
    service.create_snapshot(
        RESEARCH, {"target_notional": 500}
    )  # inactive drafts are fine
    assert active_research_parameters(store) == ({}, None)

    change = service.propose(
        StrategyParameterChange(
            strategy_id=RESEARCH, proposed_parameters={"target_notional": 500}
        )
    )
    assert active_research_parameters(store) == ({}, None)  # proposed is not active
    with pytest.raises(ValueError, match="golden-set eval"):
        service.approve(change.id)
    attach_eval(store, change)
    service.approve(change.id)
    params, snapshot_id = active_research_parameters(store)
    assert (
        params == {"target_notional": 500.0}
        and snapshot_id == service.get_active_id(RESEARCH)
        if hasattr(service, "get_active_id")
        else snapshot_id == service.active_snapshot(RESEARCH).id
    )
    # Other strategies keep the old, looser rules.
    assert service.create_snapshot(
        "long_momentum_v1", {"min_momentum": 0.1}, active=True
    ).active


def test_apply_overrides_only_the_given_settings():
    graph = apply_graph(
        ResearchGraphConfig(), {"analysts": ["market"], "max_risk_rounds": 2}
    )
    assert (
        graph.analysts == ("market",)
        and graph.max_risk_rounds == 2
        and graph.max_debate_rounds == 1
    )
    bridge = apply_bridge(BridgeConfig(), {"target_notional": 250.0})
    assert (
        bridge.target_notional == 250.0
        and bridge.default_max_loss_pct == BridgeConfig().default_max_loss_pct
    )
    assert apply_bridge(BridgeConfig(), {}) == BridgeConfig()


def test_research_run_uses_the_approved_analysts_and_models():
    store = InMemoryStore()
    built = []

    def factory():
        built.append(1)
        return scripted_pair()

    service = make_service(store)
    service._llm_factory = factory
    first = service.analyze("AAPL", trade_date="2025-01-02")
    assert first.parameter_snapshot_id is None and len(first.analysts) == 4

    snapshot_id = approve(
        store, {"analysts": ["market", "news"], "quick_model": "claude-haiku-5-5"}
    )
    second = service.analyze("AAPL", trade_date="2025-01-03")
    assert second.parameter_snapshot_id == snapshot_id
    assert (
        second.analysts == ["market", "news"]
        and second.quick_model == "claude-haiku-5-5"
    )
    assert len(built) == 2  # clients rebuilt once for the new model
    started = [
        e
        for e in store.list_audit_events()
        if e["event_type"] == "research_run_started"
    ][-1]
    assert started["payload"]["parameter_snapshot_id"] == snapshot_id

    service.analyze("AAPL", trade_date="2025-01-06")
    assert len(built) == 2  # unchanged settings reuse the clients

    approve(
        store, {"analysts": ["market"]}
    )  # no model named: back to the configured models
    fourth = service.analyze("AAPL", trade_date="2025-01-07")
    assert fourth.quick_model == first.quick_model and len(built) == 3


def test_bridge_sizes_with_the_approved_target_notional():
    store, _, run, _, service = bridge_setup()
    snapshot_id = approve(store, {"target_notional": 505.0})
    result = service.propose(run.id)
    assert result["parameter_snapshot_id"] == snapshot_id
    proposal = store.get_proposal(result["proposal_id"])
    assert proposal.quantity * proposal.limit_price <= 505.0
    assert proposal.quantity == int(505.0 // proposal.limit_price)
