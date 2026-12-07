import asyncio
from datetime import UTC, date, datetime, timedelta

from trading_platform_api.broker.gateway import (
    ExitBracket,
    MockRobinhoodGateway,
    RobinhoodMCPGateway,
)
from trading_platform_api.broker.results import RealizedResultsService, latest_realized
from trading_platform_api.core.models import (
    BacktestRecord,
    OrderProposal,
    OrderSide,
    OrderType,
    ProtectiveOrder,
    ProtectiveOrderStatus,
)
from trading_platform_api.strategies.scoring import StrategyScorer, attach_realized
from trading_platform_api.core.store import InMemoryStore
from builders import REQUIRED, with_defaults

T0 = datetime(2026, 11, 2, 15, tzinfo=UTC)


def run(coro):
    return asyncio.run(coro)


class ResultsBroker(MockRobinhoodGateway):
    def __init__(self, trades):
        super().__init__()
        self.trades = trades

    async def realized_pnl(self, start, end):
        return {
            "total": 9.5,
            "rate_pct": 1.5,
            "trade_count": len(self.trades),
            "buckets": [],
        }

    async def pnl_trades(self, span="3month"):
        return self.trades


def proposal(symbol, side, **fields):
    f = with_defaults(
        {
            "strategy": REQUIRED,
            "created": REQUIRED,
            "status": "filled",
            "exit_status": None,
        },
        fields,
    )
    strategy, created, status, exit_status = (
        f.strategy,
        f.created,
        f.status,
        f.exit_status,
    )
    p = OrderProposal(
        agent_id="a",
        symbol=symbol,
        side=side,
        quantity=1,
        order_type=OrderType.LIMIT,
        limit_price=100,
        strategy_id=strategy,
        status=status,
        created_at=created,
        updated_at=created,
    )
    if exit_status:
        p.protective_order = ProtectiveOrder(
            symbol=symbol,
            quantity=1,
            take_profit_price=110,
            stop_loss_price=95,
            status=exit_status,
            updated_at=created,
        )
    return p


def test_trades_are_attributed_to_the_strategy_that_made_the_position():
    store = InMemoryStore()
    for p in (
        proposal("AAPL", OrderSide.BUY, strategy="llm_multi_agent_v1", created=T0),
        proposal(
            "AAPL",
            OrderSide.SELL,
            strategy="llm_multi_agent_v1",
            created=T0 + timedelta(days=3),
        ),
        proposal(
            "MSFT",
            OrderSide.BUY,
            strategy="long_momentum_v1",
            created=T0,
            exit_status=ProtectiveOrderStatus.STOP_LOSS_FILLED,
        ),
        proposal("NVDA", OrderSide.BUY, strategy="long_momentum_v1", created=T0),
    ):
        store.add_proposal(p)
    trades = [
        {
            "symbol": "AAPL",
            "side": "sell",
            "realized_gain": "12.50",
            "executed_at": (T0 + timedelta(days=3, hours=1)).isoformat(),
        },
        {
            "symbol": "MSFT",
            "side": "sell",
            "realized_gain": {"amount": "-4.00"},
            "executed_at": (T0 + timedelta(days=1)).isoformat(),
        },
        {
            "symbol": "NVDA",
            "side": "sell",
            "realized_gain": "3",
            "executed_at": (T0 + timedelta(days=2)).isoformat(),
        },
        {
            "symbol": "TSLA",
            "side": "sell",
            "realized_gain": "-1",
            "executed_at": (T0 + timedelta(days=2)).isoformat(),
        },
        {
            "symbol": "AAPL",
            "side": "sell",
            "executed_at": T0.isoformat(),
        },  # no gain field: skipped
    ]
    broker = ResultsBroker(trades)
    result = run(
        RealizedResultsService(store, broker).collect(
            date(2026, 9, 1), date(2026, 12, 1)
        )
    )
    assert result["by_strategy"] == {
        "llm_multi_agent_v1": {
            "realized_gain": 12.5,
            "trade_count": 1,
            "win_rate": 1.0,
        },
        "long_momentum_v1": {"realized_gain": -1.0, "trade_count": 2, "win_rate": 0.5},
        "unattributed": {"realized_gain": -1.0, "trade_count": 1, "win_rate": 0.0},
    }
    assert (
        latest_realized(store)["by_strategy"]["llm_multi_agent_v1"]["realized_gain"]
        == 12.5
    )
    assert len(result["trades"]) == 4  # the trade without a gain is not stored
    assert {t["strategy_id"] for t in result["trades"]} == {
        "llm_multi_agent_v1",
        "long_momentum_v1",
        "unattributed",
    }

    record = BacktestRecord(
        strategy_id="long_momentum_v1",
        symbol="NVDA",
        metrics={"return_pct": 4, "max_drawdown_pct": 1, "trade_count": 3},
    )
    card = attach_realized(StrategyScorer().score([record]), latest_realized(store))[0]
    assert (
        card.broker_realized_gain,
        card.broker_trade_count,
        card.broker_win_rate,
    ) == (-1.0, 2, 0.5)


def test_broker_without_results_says_so():
    assert run(
        RealizedResultsService(InMemoryStore(), MockRobinhoodGateway()).collect(
            date(2026, 1, 1), date(2026, 2, 1)
        )
    ) == {"supported": False}


ACCT, RHS = "5RH00001", "123456789"
OCO_ID = "0a1b2c3d-0000-4000-8000-0000000000aa"


def wrap(data):
    return {"data": data, "guide": "..."}


class RobinhoodReplies:
    """Shapes from the live server (robinhood-trading 1.21.1)."""

    def __init__(self):
        self.calls, self.leg_state = [], "confirmed"

    async def call_tool(self, name, args):
        self.calls.append((name, args))
        reply = getattr(self, f"_{name}", None)
        if reply is None:
            raise AssertionError(name)
        return reply(args)

    def _get_accounts(self, args):
        return wrap(
            {
                "accounts": [
                    {
                        "account_number": ACCT,
                        "rhs_account_number": RHS,
                        "agentic_allowed": True,
                    }
                ]
            }
        )

    def _review_advanced_order(self, args):
        return wrap(
            {
                "quote_data": {"last_trade_price": "100"},
                "customer_approval_required": False,
            }
        )

    def _place_advanced_order(self, args):
        return wrap({"id": OCO_ID, "state": "active"})

    def _get_advanced_orders(self, args):
        legs = [
            {
                "order": {
                    "id": "leg-tp",
                    "type": "limit",
                    "price": "110",
                    "state": "cancelled",
                }
            },
            {
                "order": {
                    "id": "leg-sl",
                    "type": "market",
                    "trigger": "stop",
                    "stop_price": "95",
                    "state": self.leg_state,
                    "average_price": "94.90",
                }
            },
        ]
        return wrap(
            {
                "advanced_orders": [
                    {"id": OCO_ID, "state": "active", "advanced_order_links": legs}
                ]
            }
        )

    def _get_trade_approval_setting(self, args):
        return wrap(
            {"setting": {"account_number": ACCT, "human_must_approve_trades": True}}
        )

    def _get_trade_approvals(self, args):
        return wrap(
            {
                "approvals": [
                    {
                        "approval_id": "ap1",
                        "state": "PENDING",
                        "title": "Buy 1 AAPL",
                        "summary_lines": ["Limit $100"],
                        "created_at": "2026-12-07T15:00:00Z",
                    }
                ]
            }
        )

    def _decline_trade_approval(self, args):
        return wrap({"approval_id": args["approval_id"], "state": "declined"})

    def _get_equity_orders(self, args):
        return wrap(
            {
                "orders": [{"id": "o1", "symbol": "AAPL"}],
                "next": "" if args.get("cursor") else "c2",
            }
            if not args.get("cursor")
            else {"orders": [{"id": "o2", "symbol": "MSFT"}]}
        )

    def _get_realized_pnl(self, args):
        return wrap(
            {
                "total_returns": "25.50",
                "total_rate_of_return": "1.2",
                "data_points": [{"number_of_trades": 2}, {"number_of_trades": 1}],
            }
        )

    def _get_pnl_trade_history(self, args):
        return wrap({"trades": [{"symbol": "AAPL"}], "next_cursor": ""})


def test_robinhood_protective_order_round_trip():
    replies = RobinhoodReplies()
    gateway = RobinhoodMCPGateway(replies)
    assert run(
        gateway.review_protective_order(ExitBracket("aapl", 3, 110.0, 95.0))
    ).approved
    receipt = run(
        gateway.place_protective_order(
            ExitBracket("aapl", 3, 110.0, 95.0), ref_id="oco_p1"
        )
    )
    assert receipt.broker_order_id == OCO_ID
    assert replies.calls[2] == (
        "place_advanced_order",
        {
            "account_number": ACCT,
            "symbol": "AAPL",
            "side": "sell",
            "quantity": "3",
            "time_in_force": "gtc",
            "market_hours": "regular_hours",
            "take_profit_limit_price": "110",
            "stop_loss_stop_price": "95",
            "ref_id": "oco_p1",
        },
    )
    assert (
        run(gateway.get_protective_order(OCO_ID)).status == ProtectiveOrderStatus.ACTIVE
    )
    replies.leg_state = "partially_filled"
    update = run(gateway.get_protective_order(OCO_ID))
    assert (update.status, update.fill_price) == (
        ProtectiveOrderStatus.PARTIALLY_FILLED,
        94.9,
    )
    replies.leg_state = "filled"
    update = run(gateway.get_protective_order(OCO_ID))
    assert (update.status, update.fill_price) == (
        ProtectiveOrderStatus.STOP_LOSS_FILLED,
        94.9,
    )


def test_robinhood_approvals_orders_and_pnl_use_the_right_accounts():
    replies = RobinhoodReplies()
    gateway = RobinhoodMCPGateway(replies)
    assert run(gateway.trade_approvals_required()) is True
    approvals = run(gateway.list_trade_approvals())
    assert (
        approvals[0].approval_id,
        approvals[0].state,
        approvals[0].summary_lines,
    ) == ("ap1", "pending", ["Limit $100"])
    run(gateway.decline_trade_approval("ap1"))
    assert replies.calls[-1] == (
        "decline_trade_approval",
        {"account_number": ACCT, "approval_id": "ap1"},
    )
    orders = run(gateway.list_agent_orders(datetime(2026, 12, 1, tzinfo=UTC)))
    assert [o["id"] for o in orders] == ["o1", "o2"]
    assert (
        replies.calls[-1][1]["agent_initiated"] is True
        and replies.calls[-1][1]["cursor"] == "c2"
    )
    pnl = run(gateway.realized_pnl(date(2026, 9, 1), date(2026, 12, 1)))
    assert (pnl["total"], pnl["trade_count"]) == (25.5, 3)
    assert (
        replies.calls[-1][1]["account_number"] == RHS
    )  # the P&L tools take the rhs number
    assert run(gateway.pnl_trades("month")) == [{"symbol": "AAPL"}]
