import asyncio
import json
from datetime import UTC, datetime

import pytest

from trading_platform_api.broker.gateway import (
    MockRobinhoodGateway,
    RobinhoodMCPGateway,
)
from trading_platform_api.core.market_data import PriceBar
from trading_platform_api.core.models import (
    Agent,
    AgentRole,
    OrderProposalCreate,
    PortfolioPosition,
    ProposalStatus,
)
from trading_platform_api.core.sqlite_store import SQLiteStore
from trading_platform_api.trading import mandate
from trading_platform_api.trading.orders import OrderWorkflow
from trading_platform_api.trading.risk import RiskEngine


class LiveDouble(MockRobinhoodGateway):
    broker_name = "robinhood_mcp"

    async def account_number(self):
        return "A1"


@pytest.fixture
def book(tmp_path, monkeypatch):
    now = datetime(2025, 3, 5, 16, tzinfo=UTC)
    monkeypatch.setattr(mandate, "utc_now", lambda: now)
    path = tmp_path / "mandate.json"
    monkeypatch.setenv("TRADING_PLATFORM_MANDATE_PATH", str(path))
    config = {
        "max_trades_per_day": 2,
        "max_total_exposure": 500,
        "allowed_instruments": ["equity"],
        "universe": {
            "min_price": 10,
            "min_average_daily_dollar_volume": 0,
            "excluded_symbols": ["tsLa"],
        },
        "consent": {
            "approved_by": "operator",
            "broker": "robinhood_mcp",
            "account": "A1",
            "expires_at": "2025-03-08T00:00:00Z",
        },
    }
    store = SQLiteStore(tmp_path / "test.db")
    agent = store.add_agent(Agent(name="execution", role=AgentRole.EXECUTION))

    def build(broker=None):
        path.write_text(json.dumps(config))
        return OrderWorkflow(
            SQLiteStore(store.path), RiskEngine(), broker or MockRobinhoodGateway()
        )

    return config, build, agent.id


def create(flow, agent, symbol="AAPL", side="buy"):
    order = flow.create_proposal(
        OrderProposalCreate(
            agent_id=agent,
            symbol=symbol,
            side=side,
            quantity=2,
            limit_price=100,
            protection_plan={"stop_loss_price": 95},
        )
    )
    return flow.risk_review(order.id)


def approve(flow, agent):
    order = create(flow, agent)
    assert order.risk.approved, order.risk.reasons
    flow.protection_review(order.id)
    asyncio.run(flow.broker_review(order.id))
    return flow.approve_for_execution(order.id, approved_by="manual").id


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_trades_per_day", 0),
        ("max_total_exposure", 199),
        ("allowed_instruments", []),
        ("min_price", 101),
        ("min_average_daily_dollar_volume", 1),
        ("excluded_symbols", ["aapl"]),
    ],
)
def test_rule_names_at_risk_review(book, field, value):
    config, build, agent = book
    target = config if field in config else config["universe"]
    target[field] = value
    order = create(build(), agent)
    assert order.status == ProposalStatus.RISK_REJECTED
    assert field in order.risk.reasons[0]


def test_volume_uses_completed_sessions(book):
    config, build, agent = book
    config["universe"].update(lookback_days=2, min_average_daily_dollar_volume=1500)
    flow = build()

    def save(day, volume):
        flow.store.save_price_bars(
            [
                PriceBar(
                    symbol="AAPL",
                    timestamp=datetime(2025, 3, day, tzinfo=UTC),
                    open=100,
                    high=101,
                    low=99,
                    close=100,
                    volume=volume,
                )
            ]
        )

    save(4, 10)
    save(5, 10000)
    assert not create(flow, agent).risk.approved
    save(3, 20)
    assert create(flow, agent).risk.approved


def test_gross_includes_broker_marks_and_outstanding_orders(book):
    config, build, agent = book
    broker = MockRobinhoodGateway(
        positions=[PortfolioPosition(symbol="MSFT", quantity=2, average_price=1)]
    )
    flow = build(broker)
    first, second = approve(flow, agent), approve(flow, agent)
    asyncio.run(flow.submit(first))
    with pytest.raises(ValueError, match="max_total_exposure"):
        asyncio.run(flow.submit(second))
    assert len(broker.placed) == 1
    assert flow.store.list_audit_events()[-1]["event_type"] == "mandate_refused"


def test_reservation_serializes_two_workflows(book):
    config, build, agent = book
    config["max_trades_per_day"] = 1
    entered, release = asyncio.Event(), asyncio.Event()

    class Delayed(MockRobinhoodGateway):
        async def _place_equity_order(self, proposal):
            entered.set()
            await release.wait()
            return await super()._place_equity_order(proposal)

    a, b = build(Delayed()), build()
    one, two = approve(a, agent), approve(b, agent)

    async def race():
        task = asyncio.create_task(a.submit(one))
        await asyncio.wait_for(entered.wait(), timeout=3)
        try:
            with pytest.raises(ValueError, match="max_trades_per_day"):
                await b.submit(two)
        finally:
            release.set()
            await task

    asyncio.run(race())
    assert not b.broker.placed
    assert "max_trades_per_day" in create(build(), agent).risk.reasons[0]


def test_daily_capacity_follows_new_york_not_utc(book, monkeypatch):
    config, build, agent = book
    config["max_trades_per_day"] = 1
    flow = build()
    asyncio.run(flow.submit(approve(flow, agent)))
    monkeypatch.setattr(mandate, "utc_now", lambda: datetime(2025, 3, 6, 1, tzinfo=UTC))
    assert not create(flow, agent).risk.approved
    monkeypatch.setattr(mandate, "utc_now", lambda: datetime(2025, 3, 6, 5, tzinfo=UTC))
    assert create(flow, agent).risk.approved


def test_live_requires_account_consent_and_rechecks_after_approval(book, monkeypatch):
    config, build, agent = book
    config["consent"]["account"] = "other"
    flow = build(LiveDouble())
    order = approve(flow, agent)
    with pytest.raises(ValueError, match="consent.account"):
        asyncio.run(flow.submit(order))
    config["consent"]["account"] = "A1"
    flow = build(LiveDouble())
    monkeypatch.setattr(mandate, "utc_now", lambda: datetime(2025, 3, 8, tzinfo=UTC))
    with pytest.raises(ValueError, match="consent.expires_at"):
        asyncio.run(flow.submit(order))
    assert not flow.broker.placed


def test_live_without_file_and_direct_gateway_fail_closed(book, monkeypatch):
    config, build, agent = book
    monkeypatch.delenv("TRADING_PLATFORM_MANDATE_PATH")
    flow = build(LiveDouble())
    order = create(flow, agent)
    assert "mandate.configuration" in order.risk.reasons[0]
    with pytest.raises(ValueError, match="mandate.authorization"):
        asyncio.run(RobinhoodMCPGateway(None).place_equity_order(order))


def test_invalid_or_changed_file_blocks_without_disabling_reads(book):
    config, build, agent = book
    flow = build()
    order = approve(flow, agent)
    config["max_trades_per_day"] = -1
    invalid = build()
    assert not create(invalid, agent).risk.approved
    with pytest.raises(ValueError, match="mandate.configuration"):
        asyncio.run(flow.submit(order))
    assert asyncio.run(flow.broker.get_positions()) == []


def test_unknown_broker_result_keeps_capacity(book):
    config, build, agent = book
    config["max_trades_per_day"] = 1

    class Uncertain(MockRobinhoodGateway):
        async def _place_equity_order(self, proposal):
            raise TimeoutError

    flow = build(Uncertain())
    order = approve(flow, agent)
    with pytest.raises(TimeoutError):
        asyncio.run(flow.submit(order))
    assert not create(build(), agent).risk.approved
    with pytest.raises(ValueError, match="already dispatched"):
        asyncio.run(flow.submit(order))


def test_exit_not_limited_by_opening_caps_and_cannot_oversell(book):
    config, build, agent = book
    config.update(max_trades_per_day=0, max_total_exposure=0)
    held = PortfolioPosition(symbol="AAPL", quantity=2, average_price=100)
    flow = build(LiveDouble(positions=[held]))
    flow.store.save_position(held)

    def sell():
        order = create(flow, agent, side="sell")
        flow.protection_review(order.id)
        asyncio.run(flow.broker_review(order.id))
        flow.approve_for_execution(order.id, approved_by="human")
        return order.id

    first, second = sell(), sell()
    asyncio.run(flow.submit(first))
    with pytest.raises(ValueError, match="mandate.quantity"):
        asyncio.run(flow.submit(second))
    assert len(flow.broker.placed) == 1


def test_expiry_between_exit_cancellation_and_submission_restores_stop(
    book, monkeypatch
):
    config, build, agent = book

    class Interrupted(LiveDouble):
        async def cancel_protective_order(self, broker_order_id):
            receipt = await super().cancel_protective_order(broker_order_id)
            monkeypatch.setattr(
                mandate, "utc_now", lambda: datetime(2025, 3, 9, tzinfo=UTC)
            )
            return receipt

    held = PortfolioPosition(symbol="AAPL", quantity=2, average_price=100)
    flow = build(Interrupted(positions=[held]))
    flow.store.save_position(held)
    entry = create(flow, agent)
    entry.status = ProposalStatus.FILLED
    flow.store.save_proposal(entry)
    original = asyncio.run(flow.protective.protect(entry))
    sell = create(flow, agent, side="sell")
    flow.protection_review(sell.id)
    asyncio.run(flow.broker_review(sell.id))
    flow.approve_for_execution(sell.id, approved_by="operator")
    with pytest.raises(ValueError, match="consent.expires_at"):
        asyncio.run(flow.submit(sell.id))
    current = flow.store.get_proposal(entry.id).protective_order
    assert (
        current.status == "active"
        and current.broker_order_id != original.broker_order_id
    )
    assert not flow.broker.placed


def test_external_buy_includes_only_remaining_quantity(book):
    config, build, agent = book
    flow = build()
    order = approve(flow, agent)
    manual = {
        "id": "external",
        "side": "buy",
        "quantity": "4",
        "price": "100",
        "state": "queued",
    }
    flow.broker.placed.append(manual)
    with pytest.raises(ValueError, match="max_total_exposure"):
        asyncio.run(flow.submit(order))
    manual.update(cumulative_quantity="1", state="partially_filled")
    assert asyncio.run(flow.submit(order)).execution


def test_changed_position_during_sell_snapshot_rejected(book):
    config, build, agent = book

    class Changing(LiveDouble):
        async def get_positions(self):
            flow.store.save_position(PortfolioPosition(symbol="AAPL", quantity=0))
            return [held]

    flow = build(Changing())
    held = PortfolioPosition(symbol="AAPL", quantity=2, average_price=100)
    flow.store.save_position(held)
    sell = create(flow, agent, side="sell")
    flow.protection_review(sell.id)
    asyncio.run(flow.broker_review(sell.id))
    flow.approve_for_execution(sell.id, approved_by="operator")
    with pytest.raises(ValueError, match="account changed"):
        asyncio.run(flow.submit(sell.id))
    assert not flow.broker.placed


def test_exit_cancellation_error_releases_reservation(book, monkeypatch):
    config, build, agent = book
    held = PortfolioPosition(symbol="AAPL", quantity=2, average_price=100)
    flow = build(LiveDouble(positions=[held]))
    flow.store.save_position(held)
    sell = create(flow, agent, side="sell")
    flow.protection_review(sell.id)
    asyncio.run(flow.broker_review(sell.id))
    flow.approve_for_execution(sell.id, approved_by="operator")

    async def fail(*args):
        raise TimeoutError

    monkeypatch.setattr(flow.protective, "cancel_for_exit", fail)
    with pytest.raises(TimeoutError):
        asyncio.run(flow.submit(sell.id))
    assert flow.store.get_proposal(sell.id).dispatch_reserved_at is None


def test_bad_position_reply_is_audited(book):
    config, build, agent = book
    order = approve(build(), agent)

    class Transport:
        async def call_tool(self, name, args):
            if name == "get_equity_orders":
                return {"orders": []}
            assert name == "get_equity_positions"
            return {"invalid": []}

    flow = build(RobinhoodMCPGateway(Transport(), "A1"))
    with pytest.raises(ValueError, match="missing broker positions"):
        asyncio.run(flow.submit(order))
    assert flow.store.list_audit_events()[-1]["event_type"] == "mandate_refused"


def test_manual_sell_reserves_remaining_shares(book):
    config, build, agent = book
    held = PortfolioPosition(symbol="AAPL", quantity=3, average_price=100)
    flow = build(LiveDouble(positions=[held]))
    flow.store.save_position(held)
    flow.broker.placed.append(
        {
            "symbol": "AAPL",
            "side": "sell",
            "quantity": "3",
            "cumulative_quantity": "1",
            "state": "partially_filled",
        }
    )
    sell = create(flow, agent, side="sell")
    flow.protection_review(sell.id)
    asyncio.run(flow.broker_review(sell.id))
    flow.approve_for_execution(sell.id, approved_by="operator")
    with pytest.raises(ValueError, match="available broker position"):
        asyncio.run(flow.submit(sell.id))


def test_approval_receipt_and_real_order_count_once(book):
    config, build, agent = book
    flow = build()
    one, two = approve(flow, agent), approve(flow, agent)
    submitted = asyncio.run(flow.submit(one))
    submitted.execution.broker_order_id = "rh_ref_" + one
    flow.store.save_proposal(submitted)
    flow.broker.placed[0].update(id="real", ref_id=one, price="100")
    assert asyncio.run(flow.submit(two)).execution


@pytest.mark.parametrize("filled", [float("nan"), float("inf"), -1, 3])
def test_invalid_fill_cannot_release_capacity(filled):
    with pytest.raises(mandate.MandateRefusal, match="mandate.quantity"):
        mandate._remaining(2, filled)
