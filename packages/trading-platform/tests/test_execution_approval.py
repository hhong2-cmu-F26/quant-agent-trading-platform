"""Manual approval with auto-submit off, and the protection gate on every path.

With automatic approval disabled in the runtime execution policy, the
platform must not approve a proposal by itself, but a person's ``/approve`` must
still work: otherwise no live order could be placed at all. Every approval, manual
or automatic, needs an approved protection review, not only the scheduled cycle's.
"""

import asyncio
import importlib
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from trading_platform_api.ops.agent_os import AgentOS
from trading_platform_api.broker.gateway import MockRobinhoodGateway
from trading_platform_api.trading.execution_policy import (
    ExecutionPolicy,
    ExecutionPolicyConfig,
)
from trading_platform_api.core.models import (
    Agent,
    AgentRole,
    OrderProposalCreate,
    OrderSide,
    OrderType,
    ProposalStatus,
)
from trading_platform_api.trading.orders import OrderWorkflow
from trading_platform_api.trading.risk import RiskEngine
from trading_platform_api.core.store import InMemoryStore
from builders import with_defaults

PLAN = {"stop_loss_price": 95.0, "take_profit_price": 110.0}


def workflow(**policy):
    store = InMemoryStore()
    config = ExecutionPolicyConfig(**{"allow_auto_submit": False, **policy})
    flow = OrderWorkflow(
        store, RiskEngine(), MockRobinhoodGateway(), ExecutionPolicy(config)
    )
    agent = AgentOS(store).register_agent(Agent(name="exec", role=AgentRole.EXECUTION))
    return store, flow, agent


def reviewed(flow, agent, **fields):
    f = with_defaults({"plan": PLAN, "protect": True, "quantity": 2}, fields)
    plan, protect, quantity = f.plan, f.protect, f.quantity
    proposal = flow.create_proposal(
        OrderProposalCreate(
            agent_id=agent.id,
            symbol="AAPL",
            side=OrderSide.BUY,
            quantity=quantity,
            order_type=OrderType.LIMIT,
            limit_price=100,
            protection_plan=plan,
        )
    )
    flow.risk_review(proposal.id)
    if protect:
        flow.protection_review(proposal.id)
    asyncio.run(flow.broker_review(proposal.id))
    return proposal.id


def test_manual_reapproval_after_upgrade():
    _, flow, agent = workflow(allow_auto_submit=True)
    pid = reviewed(flow, agent)
    flow.approve_for_execution(pid)
    flow.execution_policy = ExecutionPolicy()
    with pytest.raises(ValueError, match="manual execution"):
        asyncio.run(flow.submit(pid))
    flow.approve_for_execution(pid, approved_by="alice")
    assert asyncio.run(flow.submit(pid)).status == ProposalStatus.SUBMITTED


def test_auto_submit_off_blocks_automatic_approval_but_not_a_person():
    store, flow, agent = workflow()
    proposal_id = reviewed(flow, agent)

    assert not flow.policy_review(proposal_id).execution_policy.approved
    with pytest.raises(ValueError, match="manual execution approval required"):
        flow.approve_for_execution(proposal_id)

    approved = flow.approve_for_execution(proposal_id, approved_by="  alice ")
    assert approved.status == ProposalStatus.APPROVED_FOR_EXECUTION
    assert approved.execution_policy.checks["approval"] == "manual"
    assert approved.execution_policy.checks["approved_by"] == "alice"
    event = [
        e
        for e in store.list_audit_events()
        if e["event_type"] == "order_approved_for_execution"
    ][-1]
    assert event["payload"]["approval"] == "manual"
    assert event["payload"]["approved_by"] == "alice"

    submitted = asyncio.run(flow.submit(proposal_id))
    assert submitted.status == ProposalStatus.SUBMITTED


def test_a_blank_name_is_not_a_manual_approval():
    _, flow, agent = workflow()
    proposal_id = reviewed(flow, agent)
    with pytest.raises(ValueError, match="manual execution approval required"):
        flow.approve_for_execution(proposal_id, approved_by="   ")
    decision = flow.execution_policy.evaluate(
        flow.store.get_proposal(proposal_id), approved_by="  "
    )
    assert decision.checks["approval"] == "automatic"
    assert "manual execution approval required" in decision.reasons


def test_stale_reviews_must_run_again_before_approval():
    store, flow, agent = workflow(max_review_age_minutes=30)
    proposal_id = reviewed(flow, agent)
    proposal = store.get_proposal(proposal_id)
    proposal.broker_reviewed_at = proposal.broker_reviewed_at - timedelta(hours=5)
    store.save_proposal(proposal)
    with pytest.raises(
        ValueError, match="older than 30 minutes; review the proposal again"
    ):
        flow.approve_for_execution(proposal_id, approved_by="alice")

    flow.risk_review(proposal_id)
    flow.protection_review(proposal_id)
    asyncio.run(flow.broker_review(proposal_id))
    approved = flow.approve_for_execution(proposal_id, approved_by="alice")
    assert approved.status == ProposalStatus.APPROVED_FOR_EXECUTION
    assert approved.execution_policy.checks["review_age_minutes"] < 1


def test_review_age_check_can_be_turned_off():
    store, flow, agent = workflow(max_review_age_minutes=0)
    proposal_id = reviewed(flow, agent)
    proposal = store.get_proposal(proposal_id)
    proposal.broker_reviewed_at = proposal.broker_reviewed_at - timedelta(days=3)
    store.save_proposal(proposal)
    flow.approve_for_execution(proposal_id, approved_by="alice")


def test_manual_approval_still_applies_the_notional_limit():
    _, flow, agent = workflow(max_reviewed_notional=100.0)
    proposal_id = reviewed(flow, agent, quantity=5)
    with pytest.raises(ValueError, match="reviewed notional exceeds") as raised:
        flow.approve_for_execution(proposal_id, approved_by="alice")
    assert "manual execution approval required" not in str(raised.value)


@pytest.mark.parametrize("auto", [False, True])
def test_approval_needs_an_approved_protection_review(auto):
    _, flow, agent = workflow(allow_auto_submit=auto)
    approver = None if auto else "alice"

    skipped = reviewed(flow, agent, protect=False)
    with pytest.raises(ValueError, match="protection review is not approved"):
        flow.approve_for_execution(skipped, approved_by=approver)

    refused = reviewed(
        flow, agent, plan=None
    )  # a buy without a protection plan fails the review
    with pytest.raises(ValueError, match="protection review is not approved"):
        flow.approve_for_execution(refused, approved_by=approver)
    assert flow.store.get_proposal(refused).status == ProposalStatus.BROKER_REVIEWED


def test_submit_refuses_an_approval_made_without_protection():
    store, flow, agent = workflow()
    proposal_id = reviewed(flow, agent)
    flow.approve_for_execution(proposal_id, approved_by="alice")
    proposal = store.get_proposal(proposal_id)
    proposal.protection = None  # approved before the policy checked protection
    store.save_proposal(proposal)
    with pytest.raises(ValueError, match="approved protection review"):
        asyncio.run(flow.submit(proposal_id))


def test_api_approve_is_a_manual_approval(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DB_PATH", str(tmp_path / "api.db"))
    monkeypatch.setenv("TRADING_PLATFORM_ALLOW_AUTO_SUBMIT", "false")
    import trading_platform_api.api.wiring as wiring
    from trading_platform_api.main import app

    importlib.reload(wiring)
    client = TestClient(app)
    agent = client.post("/agents", json={"name": "exec", "role": "execution"}).json()

    def proposal(**extra):
        body = {
            "agent_id": agent["id"],
            "symbol": "AAPL",
            "side": "buy",
            "quantity": 2,
            "order_type": "limit",
            "limit_price": 100,
            "protection_plan": PLAN,
            **extra,
        }
        created = client.post("/orders/proposals", json=body).json()
        for step in ("risk-review", "protection-review", "broker-review"):
            assert (
                client.post(f"/orders/proposals/{created['id']}/{step}").status_code
                == 200
            )
        return created["id"]

    first = proposal()
    approved = client.post(f"/orders/proposals/{first}/approve")
    assert approved.status_code == 200, approved.text
    assert approved.json()["execution_policy"]["checks"]["approved_by"] == "operator"

    second = proposal()
    named = client.post(
        f"/orders/proposals/{second}/approve", json={"approved_by": "alice"}
    )
    assert named.json()["execution_policy"]["checks"]["approved_by"] == "alice"
    assert (
        client.post(f"/orders/proposals/{second}/submit").json()["status"]
        == "submitted"
    )

    unprotected = client.post(
        "/orders/proposals",
        json={
            "agent_id": agent["id"],
            "symbol": "AAPL",
            "side": "buy",
            "quantity": 1,
            "order_type": "limit",
            "limit_price": 100,
            "protection_plan": PLAN,
        },
    ).json()["id"]
    client.post(f"/orders/proposals/{unprotected}/risk-review")
    client.post(f"/orders/proposals/{unprotected}/broker-review")
    refused = client.post(f"/orders/proposals/{unprotected}/approve")
    assert refused.status_code == 400
    assert "protection review is not approved" in refused.text

    too_long = client.post(
        f"/orders/proposals/{unprotected}/approve", json={"approved_by": "x" * 101}
    )
    assert too_long.status_code == 422
