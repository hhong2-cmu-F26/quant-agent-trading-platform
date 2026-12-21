"""Agent credit, M.4: the Portfolio Manager key's tier sizes its trades; probation is shadow-only."""

import importlib
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from test_agent_credit import entry
from test_research_bridge_service import setup
from trading_platform_api.trading.execution_policy import (
    ExecutionPolicy,
    ExecutionPolicyConfig,
)
from trading_platform_api.core.models import (
    StrategyParameterChange,
    BrokerReview,
    CreditTierState,
    OrderProposal,
    OrderSide,
    OrderType,
    ProtectionDecision,
    ResearchRun,
    RiskDecision,
    utc_now,
)
from trading_platform_api.research.bridge import service as bridge_service
from trading_platform_api.research.bridge.plan import (
    BridgeAction,
    OrderContext,
    plan_order,
)
from trading_platform_api.research.credit.ledger import (
    PORTFOLIO_MANAGER,
    CreditConfig,
    role_key,
)
from trading_platform_api.research.credit.tiers import (
    approve_raise,
    history_days,
    multiplier,
    risk_rank,
    sizing_for,
    sync_tiers,
)
from trading_platform_api.core.store import InMemoryStore

KEY = "portfolio_manager|a|m|v1"
EASY = CreditConfig(mode="size", prior_count=1.0, min_decisions=1.0)


def record_of(store, scores):
    for i, s in enumerate(scores):
        day = (datetime(2026, 6, 1) + timedelta(days=i)).date().isoformat()
        store.add_credit_entry(entry(f"r{i}", s, day, key=KEY, symbol=f"S{i}"))


def events(store, kind):
    return [e["payload"] for e in store.list_audit_events() if e["event_type"] == kind]


def test_tiers_order_risk_and_set_the_multiplier():
    assert risk_rank("probation") < risk_rank("watch") < risk_rank("standard")
    assert risk_rank("standard") < risk_rank("trusted")
    config = CreditConfig(watch_multiplier=0.5, trusted_multiplier=1.25)
    assert [
        multiplier(t, config) for t in ("probation", "watch", "standard", "trusted")
    ] == [
        0.0,
        0.5,
        1.0,
        1.25,
    ]


def test_a_worse_record_lowers_the_tier_at_once():
    store = InMemoryStore()
    record_of(store, [-2.0] * 12)
    sync_tiers(store, EASY, as_of="2026-06-20")
    state = store.get_credit_tier(KEY)
    assert state.tier == "probation" and state.pending_tier is None
    assert events(store, "credit_tier_lowered")[-1]["to_tier"] == "probation"


def test_a_better_record_waits_for_a_person():
    store = InMemoryStore()
    store.save_credit_tier(CreditTierState(key=KEY, tier="probation"))
    record_of(store, [2.0] * 12)
    changed = sync_tiers(store, EASY, as_of="2026-06-20")
    state = store.get_credit_tier(KEY)
    assert changed["requested"] == [KEY]
    assert state.tier == "probation" and state.pending_tier == "trusted"
    # asked once, not every day
    assert sync_tiers(store, EASY, as_of="2026-06-20")["requested"] == []
    with pytest.raises(ValueError, match="approved_by"):
        approve_raise(store, KEY, " ")
    state = approve_raise(store, KEY, "dana")
    assert (state.tier, state.pending_tier, state.approved_by) == (
        "trusted",
        None,
        "dana",
    )
    assert events(store, "credit_tier_raised")[-1]["approved_by"] == "dana"
    with pytest.raises(ValueError, match="no pending"):
        approve_raise(store, KEY, "dana")


def test_a_pending_raise_is_withdrawn_when_the_record_falls_back():
    store = InMemoryStore()
    store.save_credit_tier(
        CreditTierState(key=KEY, tier="standard", pending_tier="trusted")
    )
    record_of(store, [0.0] * 12)
    assert sync_tiers(store, EASY, as_of="2026-06-20")["cleared"] == [KEY]
    assert store.get_credit_tier(KEY).pending_tier is None


def run_for(rating="Buy"):
    return ResearchRun(
        symbol="AAPL",
        trade_date="2025-01-02",
        status="completed",
        rating=rating,
        agent_id="a",
        deep_model="m",
        portfolio_decision={"rating": rating, "executive_summary": "go"},
    )


def test_the_bridge_sizes_by_tier_and_marks_the_proposal():
    run = run_for()
    full = plan_order(run, OrderContext(agent_id="a", reference_price=100.0))
    watch = plan_order(
        run,
        OrderContext(agent_id="a", reference_price=100.0),
        sizing={"key": KEY, "tier": "watch", "multiplier": 0.5},
    )
    assert watch.request.quantity == full.request.quantity // 2
    assert watch.request.credit_tier == "watch"
    assert "credit tier watch: notional x0.5" in watch.request.rationale
    assert full.request.credit_tier is None
    shadow = plan_order(
        run,
        OrderContext(agent_id="a", reference_price=100.0),
        sizing={"key": KEY, "tier": "probation", "multiplier": 0.0},
    )
    assert shadow.action == BridgeAction.NONE and "shadow only" in shadow.reason
    # a sell lowers risk, so probation lets it through
    sell = plan_order(
        run_for("Sell"),
        OrderContext(agent_id="a", reference_price=100.0, position_quantity=5),
        sizing={"key": KEY, "tier": "probation", "multiplier": 0.0},
    )
    assert sell.action == BridgeAction.SELL and sell.request.credit_tier == "probation"


def test_sizing_is_off_unless_the_mode_is_size():
    store = InMemoryStore()
    run = run_for()
    assert sizing_for(store, run, CreditConfig(mode="prompt")) is None
    assert sizing_for(store, run, CreditConfig(mode="size"))["tier"] == "standard"
    store.save_credit_tier(
        CreditTierState(key=role_key(run, PORTFOLIO_MANAGER), tier="watch")
    )
    assert sizing_for(store, run, CreditConfig(mode="size"))["multiplier"] == 0.5


def test_a_probation_key_makes_no_proposal_and_the_audit_says_so(monkeypatch):
    store, _, run, _, service = setup()
    monkeypatch.setattr(
        bridge_service,
        "active_research_parameters",
        lambda store: ({"credit_mode": "size"}, None),
    )
    store.save_credit_tier(
        CreditTierState(key=role_key(run, PORTFOLIO_MANAGER), tier="probation")
    )
    result = service.propose(run.id)
    assert result["proposal_id"] is None and result["credit_tier"] == "probation"
    assert store.list_proposals() == []
    assert events(store, "credit_shadow_run")[-1]["research_run_id"] == run.id


def test_a_watch_proposal_needs_a_named_person():
    proposal = OrderProposal(
        agent_id="a",
        symbol="AAPL",
        side=OrderSide.BUY,
        quantity=1,
        order_type=OrderType.LIMIT,
        limit_price=100,
        credit_tier="watch",
        risk=RiskDecision(approved=True),
        protection=ProtectionDecision(approved=True),
        broker_review=BrokerReview(approved=True, estimated_notional=100),
        broker_reviewed_at=utc_now(),
    )
    policy = ExecutionPolicy(ExecutionPolicyConfig(allow_auto_submit=True))
    automatic = policy.evaluate(proposal)
    assert not automatic.approved
    assert "credit tier watch" in automatic.reasons[0]
    assert policy.evaluate(proposal, approved_by="dana").approved
    proposal.credit_tier = "standard"
    assert policy.evaluate(proposal).approved


def test_sizing_waits_for_forty_trading_days_of_history():
    store = InMemoryStore()
    assert history_days(store) == 0
    e = entry("r1", 1.0, "2026-06-01", key=KEY)
    e.created_at = datetime(2026, 6, 1, tzinfo=UTC)
    store.add_credit_entry(e)
    assert history_days(store, today="2026-06-15") == 10
    assert history_days(store, today="2026-08-03") >= 40


def test_tier_routes(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DB_PATH", str(tmp_path / "api.db"))
    import trading_platform_api.api.wiring as wiring
    from trading_platform_api.main import app

    wiring = importlib.reload(wiring)
    wiring.repository.save_credit_tier(
        CreditTierState(key=KEY, tier="watch", pending_tier="standard")
    )
    record_of(wiring.repository, [0.1])
    client = TestClient(app)
    assert (
        client.get("/agents/credit/tiers").json()["tiers"][0]["pending_tier"]
        == "standard"
    )
    assert client.get("/agents/credit").json()["tiers"][KEY]["tier"] == "watch"
    refused = client.post(
        "/agents/credit/tiers/approve",
        json={"key": KEY, "expected_tier": "standard", "approved_by": ""},
    )
    assert refused.status_code == 400
    done = client.post(
        "/agents/credit/tiers/approve",
        json={"key": KEY, "expected_tier": "standard", "approved_by": "dana"},
    ).json()
    assert done["tier"] == "standard" and done["approved_by"] == "dana"


def test_turning_sizing_on_needs_the_history():
    from test_research_golden import approved_set, offline_service
    from trading_platform_api.strategies.parameter_governance import (
        ParameterGovernanceService,
    )
    from trading_platform_api.research.bridge.plan import STRATEGY_ID
    from trading_platform_api.research.evals.golden_eval import run_golden_eval

    store = approved_set()
    service = offline_service(store)
    governance = ParameterGovernanceService(store)
    change = governance.propose(
        StrategyParameterChange(
            strategy_id=STRATEGY_ID, proposed_parameters={"credit_mode": "size"}
        )
    )
    run_golden_eval(service, change_id=change.id)
    run_golden_eval(service)
    with pytest.raises(ValueError, match="40 trading days of credit history"):
        governance.approve(change.id)


def test_a_fallen_record_lowers_sizing_before_the_tiers_are_synced():
    store = InMemoryStore()
    run = run_for()
    key = role_key(run, PORTFOLIO_MANAGER)
    for i in range(12):
        day = (datetime(2026, 6, 1) + timedelta(days=i)).date().isoformat()
        store.add_credit_entry(entry(f"r{i}", -2.0, day, key=key, symbol=f"S{i}"))
    assert store.get_credit_tier(key) is None
    assert sizing_for(store, run, EASY)["tier"] == "probation"
    # but a better record never raises sizing without a person
    better = InMemoryStore()
    better.save_credit_tier(CreditTierState(key=key, tier="watch"))
    record_of(better, [2.0] * 12)
    assert key == KEY
    assert sizing_for(better, run, EASY)["tier"] == "watch"


def test_monthly_review_applies_losses_and_queues_raises(monkeypatch):
    from trading_platform_api.ops.worker import ScheduledReviews
    from trading_platform_api.ops.retrospective import credit_readiness
    from trading_platform_api.research.credit import tiers

    store = InMemoryStore()
    row = dict(
        key=KEY,
        role=PORTFOLIO_MANAGER,
        tier="watch",
        interval=[-1, 0],
        reliability=-0.2,
    )
    monkeypatch.setattr(tiers, "leaderboard", lambda *args: [row])
    worker = ScheduledReviews(store)
    worker.tiers(None)
    assert store.get_credit_tier(KEY).tier == "watch"
    row.update(tier="trusted", reliability=0.2)
    worker.tiers(None)
    state = store.get_credit_tier(KEY)
    assert state.tier == "watch" and state.pending_tier == "trusted"
    assert state.evidence["reliability"] == 0.2
    assert credit_readiness(store)["mode"] == "observe"
    row.update(tier="probation")
    with pytest.raises(ValueError, match="pending tier changed"):
        approve_raise(store, KEY, "person", expected="trusted")
    assert store.get_credit_tier(KEY).tier == "probation"


def test_missing_record_or_changed_tier_blocks_approval():
    store = InMemoryStore()
    store.save_credit_tier(
        CreditTierState(key=KEY, tier="watch", pending_tier="trusted")
    )
    for expected in ("standard", "trusted"):
        with pytest.raises(ValueError, match="pending tier changed"):
            approve_raise(store, KEY, "person", expected=expected)
    assert store.get_credit_tier(KEY).tier == "watch"
