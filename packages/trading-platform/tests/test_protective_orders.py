import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from trading_platform_api.ops.agent_os import AgentOS
from trading_platform_api.broker.gateway import (
    ExitBracket,
    MockRobinhoodGateway,
    ProtectiveOrderUpdate,
)
from trading_platform_api.trading.order_sync import BrokerOrderSyncService
from trading_platform_api.broker.oversight import (
    BrokerOversightService,
    OversightConfig,
)
from trading_platform_api.trading.execution_policy import (
    ExecutionPolicy,
    ExecutionPolicyConfig,
)
from trading_platform_api.core.market_data import PriceBar
from trading_platform_api.core.models import (
    Agent,
    AgentRole,
    BrokerOrderSnapshot,
    BrokerOrderStatus,
    ExecutionReceipt,
    OrderProposal,
    OrderProposalCreate,
    OrderSide,
    OrderType,
    PortfolioPosition,
    ProtectionPlan,
    ProposalStatus,
    ProtectiveOrder,
    ProtectiveOrderStatus,
    TradeApproval,
)
from trading_platform_api.trading.orders import OrderWorkflow
from trading_platform_api.broker.paper_broker import PaperGateway
from trading_platform_api.trading.protective_orders import (
    ProtectiveOrderConfig,
    ProtectiveOrderService,
)
from trading_platform_api.trading.risk import RiskEngine
from trading_platform_api.core.store import InMemoryStore
from builders import REQUIRED, with_defaults


def run(coro):
    return asyncio.run(coro)


def buy(
    plan=ProtectionPlan(stop_loss_price=95.0, take_profit_price=110.0),
    qty=3.0,
    limit=100.0,
):
    return OrderProposal(
        agent_id="a",
        symbol="AAPL",
        side=OrderSide.BUY,
        quantity=qty,
        order_type=OrderType.LIMIT,
        limit_price=limit,
        protection_plan=plan,
    )


@pytest.mark.parametrize(
    "kwargs, market, expected",
    [
        ({}, 100.0, ()),
        (
            {"plan": ProtectionPlan(stop_loss_price=95.0)},
            100.0,
            (),
        ),  # take-profit at 1:1 -> 105
        ({"qty": 0.5}, 100.0, ("whole filled share",)),
        ({}, 94.0, ("outside the exit band",)),
        (
            {"plan": ProtectionPlan(stop_loss_price=99.9, take_profit_price=110.0)},
            100.0,
            ("closer than 0.25%",),
        ),
        (
            {"plan": ProtectionPlan(stop_loss_price=99.0, take_profit_price=99.05)},
            98.0,
            ("$0.10 apart",),
        ),
        ({"plan": ProtectionPlan(max_loss_pct=5.0)}, 100.0, ()),
        ({}, None, ("no current price",)),
    ],
)
def test_exit_prices_follow_the_broker_oco_rules(kwargs, market, expected):
    service = ProtectiveOrderService(InMemoryStore(), MockRobinhoodGateway())
    proposal = buy(**kwargs)
    prices = service.exit_prices(proposal, proposal.quantity, 100.0, market)
    if not expected:
        assert prices.ok, prices.reasons
        assert prices.stop_loss < 100 < prices.take_profit
    for fragment in expected:
        assert any(fragment in r for r in prices.reasons), prices.reasons


def test_stop_only_plan_gets_a_one_to_one_take_profit():
    service = ProtectiveOrderService(InMemoryStore(), MockRobinhoodGateway())
    prices = service.exit_prices(
        buy(plan=ProtectionPlan(stop_loss_price=95.0)), 3, 100.0, 100.0
    )
    assert (prices.quantity, prices.stop_loss, prices.take_profit) == (3, 95.0, 105.0)


def filled_workflow(broker, store=None):
    store = store or InMemoryStore()
    workflow = OrderWorkflow(
        store,
        RiskEngine(),
        broker,
        ExecutionPolicy(ExecutionPolicyConfig(allow_auto_submit=True)),
    )
    agent = AgentOS(store).register_agent(Agent(name="exec", role=AgentRole.EXECUTION))
    return store, workflow, agent


def hold(store, qty=3.0):
    # a sell's protection review checks it against the local position
    store.save_position(
        PortfolioPosition(symbol="AAPL", quantity=qty, average_price=100.0)
    )


def submit(workflow, agent, side, **fields):
    f = with_defaults({"qty": REQUIRED, "limit": REQUIRED, "plan": None}, fields)
    qty, limit, plan = f.qty, f.limit, f.plan
    proposal = workflow.create_proposal(
        OrderProposalCreate(
            agent_id=agent.id,
            symbol="AAPL",
            side=side,
            quantity=qty,
            order_type=OrderType.LIMIT,
            limit_price=limit,
            protection_plan=plan,
        )
    )
    workflow.risk_review(proposal.id)
    workflow.protection_review(proposal.id)
    run(workflow.broker_review(proposal.id))
    workflow.approve_for_execution(proposal.id)
    return run(workflow.submit(proposal.id))


def test_sync_places_a_broker_exit_after_a_buy_fills_and_a_sell_cancels_it():
    broker = MockRobinhoodGateway()
    store, workflow, agent = filled_workflow(broker)
    proposal = submit(
        workflow,
        agent,
        OrderSide.BUY,
        qty=3,
        limit=100.0,
        plan=ProtectionPlan(stop_loss_price=95.0, take_profit_price=110.0),
    )
    broker.order_snapshots[proposal.execution.broker_order_id] = BrokerOrderSnapshot(
        broker_order_id=proposal.execution.broker_order_id,
        proposal_id=proposal.id,
        symbol="AAPL",
        side=OrderSide.BUY,
        status=BrokerOrderStatus.FILLED,
        submitted_quantity=3,
        filled_quantity=3,
        average_fill_price=99.5,
    )

    result = run(BrokerOrderSyncService(store, broker).sync_submitted())
    exit_order = store.get_proposal(proposal.id).protective_order
    assert result["exits"]["placed"][0]["status"] == "active"
    assert (
        exit_order.status,
        exit_order.quantity,
        exit_order.stop_loss_price,
        exit_order.take_profit_price,
    ) == (ProtectiveOrderStatus.ACTIVE, 3, 95.0, 110.0)
    assert exit_order.broker_order_id == f"mock_oco_oco_{proposal.id}"
    run(
        BrokerOrderSyncService(store, broker).sync_submitted()
    )  # idempotent: no second exit
    assert (
        len(
            [
                e
                for e in store.list_audit_events()
                if e["event_type"] == "protective_order_recorded"
            ]
        )
        == 1
    )

    submit(workflow, agent, OrderSide.SELL, qty=3, limit=101.0)
    assert (
        store.get_proposal(proposal.id).protective_order.status
        == ProtectiveOrderStatus.CANCELLED
    )
    assert (
        broker.protective[exit_order.broker_order_id].status
        == ProtectiveOrderStatus.CANCELLED
    )


def test_triggered_exit_is_recorded_by_the_sync():
    broker = MockRobinhoodGateway()
    store = InMemoryStore()
    proposal = buy()
    proposal.status = "filled"
    store.add_proposal(proposal)
    service = ProtectiveOrderService(store, broker)
    order = run(service.protect(proposal))
    broker.protective[order.broker_order_id] = ProtectiveOrderUpdate(
        ProtectiveOrderStatus.STOP_LOSS_FILLED, 94.8
    )
    assert run(service.sync())["changed"] == [
        {
            "proposal_id": proposal.id,
            "symbol": "AAPL",
            "status": "stop_loss_filled",
            "fill_price": 94.8,
        }
    ]


@pytest.mark.parametrize(
    "final_status",
    [ProtectiveOrderStatus.CANCELLED, ProtectiveOrderStatus.STOP_LOSS_FILLED],
)
@pytest.mark.parametrize("legacy_cancelled", [False, True])
def test_sell_waits_for_broker_to_confirm_exit_cancellation(
    final_status, legacy_cancelled
):
    class DeferredCancelBroker(MockRobinhoodGateway):
        async def cancel_protective_order(self, broker_order_id):
            self.protective[broker_order_id] = ProtectiveOrderUpdate(
                ProtectiveOrderStatus.ACTIVE, raw={"state": "pending_cancelled"}
            )
            return ExecutionReceipt(
                broker_order_id=broker_order_id, status="pending_cancel"
            )

    broker = DeferredCancelBroker()
    store, workflow, agent = filled_workflow(broker)
    proposal = buy()
    proposal.status = "filled"
    store.add_proposal(proposal)
    order = run(workflow.protective.protect(proposal))
    hold(store)
    if legacy_cancelled:
        order.status = ProtectiveOrderStatus.CANCELLED
        order.reasons = ["cancelled before a sell of the position"]

    with pytest.raises(ValueError, match="protective exit .* sell remains blocked"):
        submit(workflow, agent, OrderSide.SELL, qty=3, limit=101.0)
    assert broker.placed == []
    assert order.status == (
        ProtectiveOrderStatus.CANCELLED
        if legacy_cancelled
        else ProtectiveOrderStatus.ACTIVE
    )

    broker.protective[order.broker_order_id] = ProtectiveOrderUpdate(final_status)
    run(workflow.protective.sync())
    sell = next(p for p in store.list_proposals() if p.side == OrderSide.SELL)
    if final_status == ProtectiveOrderStatus.CANCELLED:
        run(workflow.submit(sell.id))
        assert len(broker.placed) == 1
        if legacy_cancelled:
            assert order.reasons == [
                "broker confirmed cancellation before a sell of the position"
            ]
    else:
        with pytest.raises(ValueError, match="review the sell again"):
            run(workflow.submit(sell.id))
        assert sell.status == ProposalStatus.PROPOSED
        assert broker.placed == []
    assert order.status == final_status


def test_partially_filled_exit_stays_open_until_cancellation_and_invalidates_sell_review():
    broker = MockRobinhoodGateway()
    store, workflow, agent = filled_workflow(broker)
    entry = buy()
    entry.status = ProposalStatus.FILLED
    store.add_proposal(entry)
    hold(store)
    order = run(workflow.protective.protect(entry))
    broker.protective[order.broker_order_id] = ProtectiveOrderUpdate(
        ProtectiveOrderStatus.PARTIALLY_FILLED, 95.0
    )
    assert run(workflow.protective.sync())["changed"][0]["status"] == "partially_filled"

    with pytest.raises(ValueError, match="review the sell again"):
        submit(workflow, agent, OrderSide.SELL, qty=3, limit=101.0)
    sell = next(p for p in store.list_proposals() if p.side == OrderSide.SELL)
    assert order.status == ProtectiveOrderStatus.CANCELLED
    assert order.fill_price == 95.0
    assert sell.status == ProposalStatus.PROPOSED
    assert all(
        decision is None
        for decision in (
            sell.risk,
            sell.protection,
            sell.broker_review,
            sell.execution_policy,
        )
    )
    with pytest.raises(ValueError, match="approved for execution"):
        run(workflow.submit(sell.id))
    assert broker.placed == []

    workflow.risk_review(sell.id)
    workflow.protection_review(sell.id)
    run(workflow.broker_review(sell.id))
    workflow.approve_for_execution(sell.id)
    run(workflow.submit(sell.id))
    assert len(broker.placed) == 1


@pytest.mark.parametrize("approval_id", [None, "exit-approval"])
def test_sell_waits_for_pending_exit_approval_to_be_resolved(approval_id):
    class PendingApprovalBroker(MockRobinhoodGateway):
        state = "pending"
        declined = None

        async def trade_approval_state(self, approval_id):
            return self.state

        async def decline_trade_approval(self, approval_id):
            self.declined = approval_id
            return {}

    broker = PendingApprovalBroker()
    store, workflow, agent = filled_workflow(broker)
    proposal = buy()
    proposal.status = "filled"
    proposal.protective_order = ProtectiveOrder(
        broker_order_id=f"rh_ref_oco_{proposal.id}",
        symbol="AAPL",
        quantity=3,
        stop_loss_price=95.0,
        take_profit_price=110.0,
        status=ProtectiveOrderStatus.PENDING_APPROVAL,
        raw={"approval_id": approval_id},
    )
    store.add_proposal(proposal)
    hold(store)

    with pytest.raises(ValueError, match="exit approval is unresolved"):
        submit(workflow, agent, OrderSide.SELL, qty=3, limit=101.0)
    assert broker.placed == []
    assert proposal.protective_order.status == ProtectiveOrderStatus.PENDING_APPROVAL
    assert broker.declined == approval_id

    if approval_id:
        broker.state = "declined"
        sell = next(p for p in store.list_proposals() if p.side == OrderSide.SELL)
        run(workflow.submit(sell.id))
        assert proposal.protective_order.status == ProtectiveOrderStatus.CANCELLED
        assert len(broker.placed) == 1


def test_disabled_auto_protect_places_nothing():
    store = InMemoryStore()
    proposal = buy()
    proposal.status = "filled"
    store.add_proposal(proposal)
    service = ProtectiveOrderService(
        store, MockRobinhoodGateway(), ProtectiveOrderConfig(enabled=False)
    )
    assert run(service.protect_filled()) == {
        "enabled": False,
        "placed": [],
        "blocked": [],
    }


def bar(day, *ohlc):
    """A daily AAPL bar from its open, high, low and close."""
    o, h, low, c = ohlc
    return PriceBar(
        symbol="AAPL",
        timestamp=datetime(2025, 1, day, tzinfo=UTC),
        open=o,
        high=h,
        low=low,
        close=c,
        volume=100000,
    )


@pytest.mark.parametrize(
    "next_bar, status, price",
    [
        (bar(4, 99, 100, 94, 95), "stop_loss_filled", 95.0),
        (
            bar(4, 93, 94, 90, 91),
            "stop_loss_filled",
            93.0,
        ),  # gap below the stop fills at the open
        (bar(4, 104, 111, 103, 110), "take_profit_filled", 110.0),
        (
            bar(4, 100, 112, 90, 100),
            "stop_loss_filled",
            95.0,
        ),  # both legs reached: the stop wins
    ],
)
def test_paper_exit_fills_against_later_bars(tmp_path, next_bar, status, price):
    store = InMemoryStore()
    store.save_price_bars([bar(2, 100, 101, 99.5, 100)])
    today = {"value": "2025-01-03"}
    paper = PaperGateway(
        store,
        tmp_path / "book.json",
        starting_cash=10_000,
        today=lambda: today["value"],
    )
    proposal = buy(qty=3, limit=101)
    proposal.execution = run(paper.place_equity_order(proposal))
    store.save_price_bars([bar(3, 100, 100.5, 99, 100)])
    assert run(paper.get_positions())[0].quantity == 3

    assert not run(
        paper.review_protective_order(ExitBracket("AAPL", 4, 110, 95))
    ).approved  # more than held
    receipt = run(
        paper.place_protective_order(ExitBracket("AAPL", 3, 110.0, 95.0), ref_id="p1")
    )
    assert (
        run(paper.get_protective_order(receipt.broker_order_id)).status
        == ProtectiveOrderStatus.ACTIVE
    )
    store.save_price_bars([next_bar])
    update = run(paper.get_protective_order(receipt.broker_order_id))
    assert (update.status.value, update.fill_price) == (status, price)
    assert run(paper.get_positions()) == []


class ApprovalBroker(MockRobinhoodGateway):
    def __init__(self, approvals):
        super().__init__()
        self.approvals, self.declined = approvals, []

    async def trade_approvals_required(self):
        return True

    async def list_trade_approvals(self):
        return self.approvals

    async def decline_trade_approval(self, approval_id):
        self.declined.append(approval_id)
        return {}


def test_stale_approvals_are_declined():
    now = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)
    approvals = [
        TradeApproval(approval_id="old", created_at=now - timedelta(minutes=45)),
        TradeApproval(approval_id="fresh", created_at=now - timedelta(minutes=5)),
        TradeApproval(
            approval_id="done", state="approved", created_at=now - timedelta(hours=3)
        ),
    ]
    broker, store = ApprovalBroker(approvals), InMemoryStore()
    oversight = BrokerOversightService(
        store, broker, OversightConfig(max_approval_age_minutes=30)
    )
    listed = run(oversight.approvals(now))
    assert listed["approvals_required"] is True
    assert [(a["approval_id"], a["stale"]) for a in listed["approvals"]] == [
        ("old", True),
        ("fresh", False),
        ("done", False),
    ]
    assert run(oversight.decline_stale(now)) == {
        "declined": ["old"]
    } and broker.declined == ["old"]
    assert any(
        e["event_type"] == "trade_approval_declined" for e in store.list_audit_events()
    )


def test_unknown_agent_orders_block_live_safety():
    from trading_platform_api.trading.live_safety import LiveSafetyService

    broker = MockRobinhoodGateway()
    store, workflow, agent = filled_workflow(broker)
    submit(
        workflow,
        agent,
        OrderSide.BUY,
        qty=1,
        limit=100.0,
        plan=ProtectionPlan(stop_loss_price=95.0),
    )
    oversight = BrokerOversightService(store, broker)
    assert run(oversight.unknown_agent_orders()) == []

    broker.placed.append(
        {
            "id": "stranger",
            "symbol": "TSLA",
            "side": "buy",
            "quantity": "5",
            "state": "confirmed",
            "created_at": datetime.now(UTC).isoformat(),
        }
    )
    assert [o["id"] for o in run(oversight.unknown_agent_orders())] == ["stranger"]
    report = run(LiveSafetyService(store, broker).check())
    assert (
        any(i.code == "unknown_agent_orders" for i in report.issues)
        and not report.passed
    )


@pytest.mark.parametrize(
    "during_cancel,save_error", [(False, False), (True, False), (True, True)]
)
def test_halt_preserves_or_restores_broker_exit(during_cancel, save_error, monkeypatch):
    class InterruptingBroker(MockRobinhoodGateway):
        async def cancel_protective_order(self, broker_order_id):
            receipt = await super().cancel_protective_order(broker_order_id)
            self.halt_guard.halt("operator", "during cancel")
            return receipt

    broker = InterruptingBroker()
    store, workflow, agent = filled_workflow(broker)
    entry = buy()
    entry.status = ProposalStatus.FILLED
    store.add_proposal(entry)
    hold(store)
    original = run(workflow.protective.protect(entry))
    if not during_cancel:
        broker.halt_guard.halt("operator", "before cancel")
    if save_error:
        save = store.save_proposal

        def fail_sell(proposal):
            if proposal.status == ProposalStatus.FAILED:
                raise OSError("write failed")
            return save(proposal)

        monkeypatch.setattr(store, "save_proposal", fail_sell)
    with pytest.raises(
        OSError if save_error else ValueError,
        match="write failed" if save_error else "trading_halted",
    ):
        submit(workflow, agent, OrderSide.SELL, qty=3, limit=101.0)
    assert not broker.placed
    current = store.get_proposal(entry.id).protective_order
    assert current.status == ProtectiveOrderStatus.ACTIVE
    assert current.quantity == 3
    assert (current.broker_order_id != original.broker_order_id) == during_cancel
    assert (
        broker.protective[current.broker_order_id].status
        == ProtectiveOrderStatus.ACTIVE
    )


def test_cancelled_task_restores_confirmed_cancellations(monkeypatch):
    broker = MockRobinhoodGateway()
    store, workflow, agent = filled_workflow(broker)
    entry = buy()
    entry.status = ProposalStatus.FILLED
    store.add_proposal(entry)
    hold(store)
    original = run(workflow.protective.protect(entry))
    cancel = workflow.protective.cancel_for_exit

    async def interrupt(sell, interrupted):
        await cancel(sell, interrupted)
        raise asyncio.CancelledError()

    monkeypatch.setattr(workflow.protective, "cancel_for_exit", interrupt)
    with pytest.raises(asyncio.CancelledError):
        submit(workflow, agent, OrderSide.SELL, qty=3, limit=101.0)
    restored = store.get_proposal(entry.id).protective_order
    assert restored.status == ProtectiveOrderStatus.ACTIVE
    assert restored.broker_order_id != original.broker_order_id
    assert not broker.placed
