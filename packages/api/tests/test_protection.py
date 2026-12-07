import sys
from pathlib import Path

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
    PortfolioPosition,
    ProtectionPlan,
)
from trading_platform_api.trading.orders import OrderWorkflow
from trading_platform_api.trading.protection import ProtectionService
from trading_platform_api.trading.risk import RiskEngine
from trading_platform_api.core.store import InMemoryStore


def build_workflow():
    store = InMemoryStore()
    agent_os = AgentOS(store)
    workflow = OrderWorkflow(
        store,
        RiskEngine(),
        MockRobinhoodGateway(),
        ExecutionPolicy(ExecutionPolicyConfig(allow_auto_submit=True)),
    )
    agent = agent_os.register_agent(Agent(name="protection-agent", role=AgentRole.RISK))
    return store, workflow, agent


def test_buy_entry_requires_protection_plan():
    store, workflow, agent = build_workflow()
    proposal = workflow.create_proposal(
        OrderProposalCreate(
            agent_id=agent.id,
            symbol="AAPL",
            side=OrderSide.BUY,
            quantity=1,
            order_type=OrderType.LIMIT,
            limit_price=100,
        )
    )

    reviewed = workflow.protection_review(proposal.id)

    assert reviewed.protection.approved is False
    assert (
        "buy entry requires an explicit protection plan" in reviewed.protection.reasons
    )
    assert store.list_audit_events()[-1]["event_type"] == "order_protection_reviewed"


def test_buy_entry_accepts_bounded_stop_loss_plan():
    _, workflow, agent = build_workflow()
    proposal = workflow.create_proposal(
        OrderProposalCreate(
            agent_id=agent.id,
            symbol="AAPL",
            side=OrderSide.BUY,
            quantity=1,
            order_type=OrderType.LIMIT,
            limit_price=100,
            protection_plan=ProtectionPlan(stop_loss_price=95, take_profit_price=110),
        )
    )

    reviewed = workflow.protection_review(proposal.id)

    assert reviewed.protection.approved is True
    assert reviewed.protection.checks["entry_loss_pct"] == 5


def test_buy_entry_rejects_unbounded_loss_plan():
    _, workflow, agent = build_workflow()
    proposal = workflow.create_proposal(
        OrderProposalCreate(
            agent_id=agent.id,
            symbol="AAPL",
            side=OrderSide.BUY,
            quantity=1,
            order_type=OrderType.LIMIT,
            limit_price=100,
            protection_plan=ProtectionPlan(stop_loss_price=80),
        )
    )

    reviewed = workflow.protection_review(proposal.id)

    assert reviewed.protection.approved is False
    assert (
        "entry loss exceeds configured protection limit" in reviewed.protection.reasons
    )


def test_sell_exit_requires_existing_position_quantity():
    store, workflow, agent = build_workflow()
    store.save_position(PortfolioPosition(symbol="AAPL", quantity=2, average_price=100))
    proposal = workflow.create_proposal(
        OrderProposalCreate(
            agent_id=agent.id,
            symbol="AAPL",
            side=OrderSide.SELL,
            quantity=3,
            order_type=OrderType.LIMIT,
            limit_price=105,
        )
    )

    reviewed = workflow.protection_review(proposal.id)

    assert reviewed.protection.approved is False
    assert "sell exit quantity exceeds current position" in reviewed.protection.reasons
