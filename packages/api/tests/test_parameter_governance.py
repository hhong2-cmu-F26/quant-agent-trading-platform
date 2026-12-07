import sys
from pathlib import Path

API_DIR = Path(__file__).resolve().parents[1]
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from trading_platform_api.core.models import (
    ParameterChangeStatus,
    StrategyParameterChange,
)
from trading_platform_api.strategies.parameter_governance import (
    ParameterGovernanceService,
)
from trading_platform_api.core.store import InMemoryStore


def test_parameter_change_requires_approval_before_becoming_active_snapshot():
    store = InMemoryStore()
    service = ParameterGovernanceService(store)
    baseline = service.create_snapshot(
        "long_momentum_v1",
        {"min_momentum": 0.03, "max_volatility": 0.6, "target_notional": 500},
        active=True,
    )
    change = service.propose(
        StrategyParameterChange(
            strategy_id="long_momentum_v1",
            proposed_parameters={
                "min_momentum": 0.02,
                "max_volatility": 0.5,
                "target_notional": 750,
            },
            rationale="better holdout score",
            evidence={"backtest_id": "backtest_1"},
            proposed_by="agent_1",
        )
    )

    assert service.active_snapshot("long_momentum_v1").id == baseline.id
    approved = service.approve(change.id, approved_by="operator")
    active = service.active_snapshot("long_momentum_v1")

    assert approved.status == ParameterChangeStatus.APPROVED
    assert approved.approved_snapshot_id == active.id
    assert active.parameters["target_notional"] == 750
    assert store.get_parameter_snapshot(baseline.id).active is False
    assert store.list_audit_events()[-1]["event_type"] == "parameter_change_approved"


def test_parameter_change_can_be_rejected_without_changing_active_snapshot():
    store = InMemoryStore()
    service = ParameterGovernanceService(store)
    baseline = service.create_snapshot(
        "long_momentum_v1", {"target_notional": 500}, active=True
    )
    change = service.propose(
        StrategyParameterChange(
            strategy_id="long_momentum_v1",
            proposed_parameters={"target_notional": 2_000},
            rationale="too aggressive",
        )
    )

    rejected = service.reject(
        change.id, reason="position size too high", approved_by="operator"
    )

    assert rejected.status == ParameterChangeStatus.REJECTED
    assert rejected.rejection_reason == "position size too high"
    assert service.active_snapshot("long_momentum_v1").id == baseline.id
