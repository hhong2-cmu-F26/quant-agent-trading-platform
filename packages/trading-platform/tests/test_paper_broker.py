import asyncio
from datetime import UTC, datetime

import pytest

from trading_platform_api.broker.factory import build_broker_gateway_from_env
from trading_platform_api.core.market_data import PriceBar
from trading_platform_api.core.models import (
    ExecutionReceipt,
    OrderProposal,
    OrderSide,
    OrderType,
)
from trading_platform_api.broker.paper_broker import PaperGateway
from trading_platform_api.core.sqlite_store import SQLiteStore
from trading_platform_api.core.store import InMemoryStore


def bar(day, *ohlc, symbol="AAPL"):
    """A daily bar from its open, high, low and close."""
    o, h, l, c = ohlc  # noqa: E741
    return PriceBar(
        symbol=symbol,
        timestamp=datetime(2025, 1, day, tzinfo=UTC),
        open=o,
        high=h,
        low=l,
        close=c,
        volume=100000,
    )


def order(side=OrderSide.BUY, qty=10, limit=99.0, order_type=OrderType.LIMIT):
    return OrderProposal(
        agent_id="a",
        symbol="AAPL",
        side=side,
        quantity=qty,
        order_type=order_type,
        limit_price=limit,
    )


def run(coro):
    return asyncio.run(coro)


def place(gateway, proposal):
    proposal.execution = run(gateway.place_equity_order(proposal))
    return proposal


@pytest.fixture
def setup(tmp_path):
    store = InMemoryStore()
    store.save_price_bars([bar(2, 100, 101, 99.5, 100)])
    today = {"value": "2025-01-03"}
    gateway = PaperGateway(
        store,
        tmp_path / "book.json",
        starting_cash=10_000,
        today=lambda: today["value"],
    )
    return store, gateway, today


def test_buy_limit_fills_on_next_bar_that_trades_through(setup):
    store, gateway, _ = setup
    proposal = place(gateway, order(limit=99.0))
    assert run(gateway.get_equity_order(proposal)).status == "submitted"
    assert run(gateway.get_account()).buying_power == pytest.approx(
        10_000 - 990 * 1.0005
    )

    store.save_price_bars(
        [bar(3, 99.5, 100, 98, 99)]
    )  # opens above, trades through the limit
    snapshot = run(gateway.get_equity_order(proposal))
    assert (
        snapshot.status == "filled"
        and snapshot.average_fill_price == 99.0
        and snapshot.filled_quantity == 10
    )
    account = run(gateway.get_account())
    assert account.cash == pytest.approx(10_000 - 990 * 1.0005)
    assert account.equity == pytest.approx(10_000 - 990 * 1.0005 + 10 * 99)
    assert [(p.symbol, p.quantity) for p in run(gateway.get_positions())] == [
        ("AAPL", 10)
    ]


def test_gap_down_fills_at_open_and_sell_round_trip(setup):
    store, gateway, today = setup
    buy = place(gateway, order(limit=99.0))
    store.save_price_bars([bar(3, 97, 98, 96, 97.5)])
    assert run(gateway.get_equity_order(buy)).average_fill_price == pytest.approx(
        97 * 1.0005
    )
    today["value"] = "2025-01-06"
    sell = place(gateway, order(side=OrderSide.SELL, limit=100.0))
    store.save_price_bars([bar(6, 99, 101, 98, 100)])
    assert run(gateway.get_equity_order(sell)).average_fill_price == 100
    assert run(gateway.get_positions()) == []
    assert run(gateway.get_account()).cash == pytest.approx(10_000 + 30 - 1970 * 0.0005)


def test_unfilled_day_order_expires(setup):
    store, gateway, _ = setup
    proposal = place(gateway, order(limit=90.0))
    store.save_price_bars([bar(3, 99, 100, 98, 99), bar(6, 99, 100, 98, 99)])
    snapshot = run(gateway.get_equity_order(proposal))
    assert snapshot.status == "cancelled" and "expired" in snapshot.raw["note"]
    assert run(gateway.get_account()).buying_power == pytest.approx(10_000)


def test_review_rejects_overspend_and_naked_sell(setup):
    _, gateway, _ = setup
    big = run(gateway.review_equity_order(order(qty=200, limit=99)))
    assert not big.approved and "buying power" in big.warnings[0]
    naked = run(
        gateway.review_equity_order(order(side=OrderSide.SELL, qty=1, limit=99))
    )
    assert not naked.approved
    assert run(gateway.review_equity_order(order(qty=10, limit=99))).approved


def test_quotes_and_tradability_come_from_stored_bars(setup):
    _, gateway, _ = setup
    quote = run(gateway.get_equity_quotes(["aapl", "msft"]))
    assert [q.symbol for q in quote] == ["AAPL"] and quote[0].last_trade_price == 100
    states = {
        t.symbol: t.state for t in run(gateway.get_equity_tradability(["AAPL", "MSFT"]))
    }
    assert states == {"AAPL": "tradable", "MSFT": "unknown"}


def test_book_is_shared_through_the_state_file(setup, tmp_path):
    store, gateway, today = setup
    place(gateway, order())
    other = PaperGateway(store, tmp_path / "book.json", today=lambda: today["value"])
    assert run(other.get_account()).buying_power == pytest.approx(10_000 - 990 * 1.0005)


def test_factory_builds_paper_gateway_beside_the_database(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_BROKER_GATEWAY", "paper")
    monkeypatch.delenv("TRADING_PLATFORM_PAPER_STATE_PATH", raising=False)
    gateway = build_broker_gateway_from_env(SQLiteStore(tmp_path / "x.db"))
    assert (
        isinstance(gateway, PaperGateway)
        and gateway.state_path == tmp_path / "x.paper.json"
    )
    with pytest.raises(ValueError):
        build_broker_gateway_from_env()


def test_paper_fill_reconciles_through_the_order_workflow(setup):
    from trading_platform_api.ops.agent_os import AgentOS
    from trading_platform_api.trading.order_sync import BrokerOrderSyncService
    from trading_platform_api.trading.execution_policy import (
        ExecutionPolicy,
        ExecutionPolicyConfig,
    )
    from trading_platform_api.core.models import Agent, AgentRole, OrderProposalCreate
    from trading_platform_api.trading.orders import OrderWorkflow
    from trading_platform_api.trading.risk import RiskEngine

    store, gateway, _ = setup
    workflow = OrderWorkflow(
        store,
        RiskEngine(),
        gateway,
        ExecutionPolicy(ExecutionPolicyConfig(allow_auto_submit=True)),
    )
    agent = AgentOS(store).register_agent(Agent(name="paper", role=AgentRole.EXECUTION))
    proposal = workflow.create_proposal(
        OrderProposalCreate(
            agent_id=agent.id,
            symbol="AAPL",
            side=OrderSide.BUY,
            quantity=2,
            order_type=OrderType.LIMIT,
            limit_price=99,
            protection_plan={"max_loss_pct": 5},
        )
    )
    workflow.risk_review(proposal.id)
    workflow.protection_review(proposal.id)
    run(workflow.broker_review(proposal.id))
    workflow.approve_for_execution(proposal.id)
    run(workflow.submit(proposal.id))
    sync = BrokerOrderSyncService(store, gateway)
    run(sync.sync_submitted())
    assert (
        store.get_proposal(proposal.id).status == "submitted"
    )  # no bar on or after the order day yet

    store.save_price_bars([bar(3, 98.5, 99.5, 98, 99)])
    run(sync.sync_submitted())
    assert store.get_proposal(proposal.id).status == "filled"
    assert store.get_position("AAPL").quantity == 2 and store.get_position(
        "AAPL"
    ).average_price == pytest.approx(98.5 * 1.0005)
