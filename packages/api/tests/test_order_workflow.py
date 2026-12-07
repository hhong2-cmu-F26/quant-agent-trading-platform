import asyncio
import sys
from pathlib import Path

import pytest

API_DIR = Path(__file__).resolve().parents[1]
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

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
)
from trading_platform_api.trading.orders import OrderWorkflow
from trading_platform_api.trading.risk import RiskEngine
from trading_platform_api.core.store import InMemoryStore


def build_workflow() -> tuple[AgentOS, OrderWorkflow, InMemoryStore]:
    store = InMemoryStore()
    agent_os = AgentOS(store)
    workflow = OrderWorkflow(
        store,
        RiskEngine(),
        MockRobinhoodGateway(),
        ExecutionPolicy(ExecutionPolicyConfig(allow_auto_submit=True)),
    )
    return agent_os, workflow, store


def test_order_flow_requires_risk_before_broker_review():
    agent_os, workflow, _ = build_workflow()
    agent = agent_os.register_agent(
        Agent(name="exec-agent-test", role=AgentRole.EXECUTION)
    )
    proposal = workflow.create_proposal(
        OrderProposalCreate(
            agent_id=agent.id,
            symbol="AAPL",
            side=OrderSide.BUY,
            quantity=1,
            order_type=OrderType.LIMIT,
            limit_price=100,
            rationale="test proposal",
        )
    )

    with pytest.raises(ValueError, match="risk approved"):
        asyncio.run(workflow.broker_review(proposal.id))

    reviewed = workflow.risk_review(proposal.id)
    assert reviewed.status == "risk_approved"


def test_full_order_flow_reaches_submitted_with_mock_broker():
    agent_os, workflow, _ = build_workflow()
    agent = agent_os.register_agent(
        Agent(name="exec-agent-full", role=AgentRole.EXECUTION)
    )
    proposal = workflow.create_proposal(
        OrderProposalCreate(
            agent_id=agent.id,
            symbol="MSFT",
            side=OrderSide.BUY,
            quantity=2,
            order_type=OrderType.LIMIT,
            limit_price=100,
            protection_plan={"max_loss_pct": 5},
            rationale="test proposal",
        )
    )

    workflow.risk_review(proposal.id)
    workflow.protection_review(proposal.id)
    asyncio.run(workflow.broker_review(proposal.id))
    workflow.approve_for_execution(proposal.id)
    submitted = asyncio.run(workflow.submit(proposal.id))

    assert submitted.status == "submitted"
    assert submitted.execution is not None
    assert submitted.execution.broker_order_id.startswith("mock_")


def test_submitted_order_can_be_cancelled_with_mock_broker():
    agent_os, workflow, store = build_workflow()
    agent = agent_os.register_agent(
        Agent(name="exec-agent-cancel", role=AgentRole.EXECUTION)
    )
    proposal = workflow.create_proposal(
        OrderProposalCreate(
            agent_id=agent.id,
            symbol="MSFT",
            side=OrderSide.BUY,
            quantity=2,
            order_type=OrderType.LIMIT,
            limit_price=100,
            protection_plan={"max_loss_pct": 5},
            rationale="cancel test",
        )
    )

    workflow.risk_review(proposal.id)
    workflow.protection_review(proposal.id)
    asyncio.run(workflow.broker_review(proposal.id))
    workflow.approve_for_execution(proposal.id)
    asyncio.run(workflow.submit(proposal.id))
    cancelled = asyncio.run(workflow.cancel(proposal.id))

    assert cancelled.status == "cancelled"
    assert cancelled.execution.status == "cancelled"
    assert store.list_audit_events()[-1]["event_type"] == "order_cancelled"


def test_cancel_requires_submitted_order():
    agent_os, workflow, _ = build_workflow()
    agent = agent_os.register_agent(
        Agent(name="exec-agent-cancel-block", role=AgentRole.EXECUTION)
    )
    proposal = workflow.create_proposal(
        OrderProposalCreate(
            agent_id=agent.id,
            symbol="MSFT",
            side=OrderSide.BUY,
            quantity=2,
            order_type=OrderType.LIMIT,
            limit_price=100,
        )
    )

    with pytest.raises(ValueError, match="submitted"):
        asyncio.run(workflow.cancel(proposal.id))


def test_risk_rejects_missing_limit_price():
    agent_os, workflow, _ = build_workflow()
    agent = agent_os.register_agent(Agent(name="risk-agent-test", role=AgentRole.RISK))
    proposal = workflow.create_proposal(
        OrderProposalCreate(
            agent_id=agent.id,
            symbol="TSLA",
            side=OrderSide.BUY,
            quantity=1,
            order_type=OrderType.MARKET,
            rationale="market order should be blocked in v1",
        )
    )

    reviewed = workflow.risk_review(proposal.id)

    assert reviewed.status == "risk_rejected"
    assert reviewed.risk is not None
    assert "limit price is required" in reviewed.risk.reasons


def test_execution_policy_blocks_broker_warnings_by_default():
    store = InMemoryStore()
    agent_os = AgentOS(store)
    workflow = OrderWorkflow(store, RiskEngine(), MockRobinhoodGateway())
    agent = agent_os.register_agent(
        Agent(name="warning-agent", role=AgentRole.EXECUTION)
    )
    proposal = workflow.create_proposal(
        OrderProposalCreate(
            agent_id=agent.id,
            symbol="GME",
            side=OrderSide.BUY,
            quantity=1,
            order_type=OrderType.LIMIT,
            limit_price=10,
            rationale="warning test",
        )
    )

    workflow.risk_review(proposal.id)
    asyncio.run(workflow.broker_review(proposal.id))
    reviewed = workflow.policy_review(proposal.id)

    assert reviewed.execution_policy is not None
    assert reviewed.execution_policy.approved is False
    assert "broker review returned warnings" in reviewed.execution_policy.reasons
    assert "manual execution approval required" in reviewed.execution_policy.reasons
