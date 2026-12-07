import asyncio
import json
import sys
from pathlib import Path

API_DIR = Path(__file__).resolve().parents[1]
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

import pytest

from trading_platform_api.broker.gateway import (
    HTTPMCPTransport,
    MCPTransportError,
    MockRobinhoodGateway,
    RobinhoodMCPGateway,
)
from trading_platform_api.broker.factory import build_broker_gateway_from_env
from trading_platform_api.core.models import OrderProposal, OrderSide, OrderType


ACCT = "5RH00001"
ORDER_ID = "0a1b2c3d-0000-4000-8000-00000000abcd"


def wrap(data):
    return {"data": data, "guide": "how to present this"}


class FakeTransport:
    """Replies shaped like Robinhood's Trading MCP server (robinhood-trading 1.21.1)."""

    def __init__(self, order_checks=None, approval_required=False, orders=None):
        self.calls = []
        self.order_checks = order_checks or {}
        self.approval_required = approval_required
        self.orders = orders

    async def call_tool(self, tool_name, arguments):
        self.calls.append((tool_name, arguments))
        if tool_name == "get_accounts":
            return wrap(
                {
                    "accounts": [
                        {"account_number": "5RH00000", "agentic_allowed": False},
                        {
                            "account_number": ACCT,
                            "agentic_allowed": True,
                            "deactivated": False,
                        },
                    ]
                }
            )
        if tool_name == "get_portfolio":
            return wrap(
                {
                    "total_value": "8000.00",
                    "cash": "3500.00",
                    "buying_power": {
                        "buying_power": "5000.00",
                        "unleveraged_buying_power": "4000.00",
                    },
                }
            )
        if tool_name == "get_equity_positions":
            if arguments.get("cursor") == "p2":
                return wrap(
                    {
                        "positions": [
                            {
                                "symbol": "msft",
                                "quantity": "2",
                                "average_buy_price": "410",
                            }
                        ]
                    }
                )
            return wrap(
                {
                    "positions": [
                        {
                            "symbol": "AAPL",
                            "quantity": "4.0000",
                            "average_buy_price": "175.50",
                        },
                        {"symbol": "GONE", "quantity": "0"},
                    ],
                    "next": "p2",
                }
            )
        if tool_name == "get_equity_quotes":
            return wrap(
                {
                    "results": [
                        {
                            "symbol": "AAPL",
                            "quote": {
                                "symbol": "AAPL",
                                "bid_price": "189.90",
                                "ask_price": "190.10",
                                "last_trade_price": "190.00",
                                "previous_close": "188.50",
                            },
                            "close": {"symbol": "AAPL", "price": "188.50"},
                        }
                    ]
                }
            )
        if tool_name == "get_equity_tradability":
            return wrap(
                {
                    "results": [
                        {"symbol": "AAPL", "tradeable": True, "state": "active"},
                        {"symbol": "ZZZZ", "tradeable": False, "state": "inactive"},
                    ]
                }
            )
        if tool_name == "review_equity_order":
            return wrap(
                {
                    "symbol": "AAPL",
                    "order_checks": self.order_checks,
                    "quote_data": {
                        "ask_price": "100.50",
                        "bid_price": "100.40",
                        "last_trade_price": "100.45",
                    },
                    "customer_approval_required": self.approval_required,
                }
            )
        if tool_name == "place_equity_order":
            if self.approval_required:
                return wrap(
                    {"customer_approval_required": True, "approval_id": "appr-1"}
                )
            return wrap({"id": ORDER_ID, "state": "unconfirmed"})
        if tool_name == "cancel_equity_order":
            return wrap({})
        if tool_name == "get_equity_orders":
            if self.orders is not None:
                return wrap({"orders": self.orders})
            return wrap(
                {
                    "orders": [
                        {
                            "id": arguments.get("order_id"),
                            "symbol": "AAPL",
                            "side": "buy",
                            "state": "filled",
                            "quantity": "2.00000000",
                            "cumulative_quantity": "2.00000000",
                            "average_price": "101.25",
                        }
                    ]
                }
            )
        raise AssertionError(f"unexpected tool {tool_name}")


def limit_buy(**kw):
    return OrderProposal(
        agent_id="agent_1",
        symbol="aapl",
        side=OrderSide.BUY,
        quantity=2,
        order_type=OrderType.LIMIT,
        limit_price=100,
        **kw,
    )


def test_robinhood_gateway_builds_review_and_place_payloads():
    transport = FakeTransport()
    gateway = RobinhoodMCPGateway(transport)
    proposal = limit_buy()

    review = asyncio.run(gateway.review_equity_order(proposal))
    receipt = asyncio.run(gateway.place_equity_order(proposal))
    cancel = asyncio.run(gateway.cancel_equity_order(receipt.broker_order_id))

    assert review.approved is True and review.warnings == []
    assert review.estimated_notional == 200.0
    assert receipt.broker_order_id == ORDER_ID and receipt.status == "unconfirmed"
    assert cancel.status == "cancel_requested"
    order = {
        "account_number": ACCT,
        "symbol": "AAPL",
        "side": "buy",
        "type": "limit",
        "quantity": "2",
        "time_in_force": "gfd",
        "market_hours": "regular_hours",
        "limit_price": "100",
    }
    assert transport.calls == [
        ("get_accounts", {}),
        ("review_equity_order", order),
        ("place_equity_order", {**order, "ref_id": proposal.id}),
        ("cancel_equity_order", {"account_number": ACCT, "order_id": ORDER_ID}),
    ]


def test_order_checks_block_the_review():
    gateway = RobinhoodMCPGateway(
        FakeTransport(order_checks={"alertType": "equity_not_enough_bp"})
    )
    review = asyncio.run(gateway.review_equity_order(limit_buy()))
    assert review.approved is False and review.warnings == ["equity_not_enough_bp"]


def test_order_sent_for_approval_is_pending_then_found_by_search():
    transport = FakeTransport(approval_required=True, orders=[])
    gateway = RobinhoodMCPGateway(transport, account_number=ACCT)
    proposal = limit_buy()
    review = asyncio.run(gateway.review_equity_order(proposal))
    assert (
        review.approved
        and review.warnings == []
        and review.raw["customer_approval_required"] is True
    )
    receipt = asyncio.run(gateway.place_equity_order(proposal))
    assert (
        receipt.status == "pending_approval"
        and receipt.broker_order_id == f"rh_ref_{proposal.id}"
    )
    proposal.execution = receipt

    snapshot = asyncio.run(gateway.get_equity_order(proposal))
    assert snapshot.status == "pending"
    search = transport.calls[-1][1]
    assert (
        search["symbol"] == "AAPL"
        and search["agent_initiated"] is True
        and search["created_at_gte"].endswith("Z")
    )

    transport.orders = [
        {"id": "newer", "side": "buy", "quantity": "2", "state": "confirmed"},
        {
            "id": ORDER_ID,
            "side": "buy",
            "quantity": "2",
            "state": "partially_filled",
            "cumulative_quantity": "1",
            "average_price": "99.9",
        },
        {"id": "other", "side": "sell", "quantity": "2", "state": "filled"},
    ]
    snapshot = asyncio.run(gateway.get_equity_order(proposal))
    assert (snapshot.broker_order_id, snapshot.status, snapshot.filled_quantity) == (
        ORDER_ID,
        "partially_filled",
        1,
    )


def test_robinhood_gateway_parses_account_and_portfolio_payloads():
    transport = FakeTransport()
    gateway = RobinhoodMCPGateway(transport)

    account = asyncio.run(gateway.get_account())
    positions = asyncio.run(gateway.get_positions())

    assert (account.buying_power, account.cash, account.equity) == (5_000, 3_500, 8_000)
    assert [(p.symbol, p.quantity, p.average_price) for p in positions] == [
        ("AAPL", 4.0, 175.5),
        ("MSFT", 2.0, 410.0),
    ]
    assert [c for c in transport.calls if c[0] == "get_accounts"] == [
        ("get_accounts", {})
    ]  # cached
    assert transport.calls[1] == ("get_portfolio", {"account_number": ACCT})


def test_gateway_refuses_to_guess_between_agent_accounts():
    class TwoAgentic(FakeTransport):
        async def call_tool(self, tool_name, arguments):
            if tool_name == "get_accounts":
                return wrap(
                    {
                        "accounts": [
                            {"account_number": "a", "agentic_allowed": True},
                            {"account_number": "b", "agentic_allowed": True},
                        ]
                    }
                )
            return await super().call_tool(tool_name, arguments)

    with pytest.raises(MCPTransportError, match="ROBINHOOD_MCP_ACCOUNT_NUMBER"):
        asyncio.run(RobinhoodMCPGateway(TwoAgentic()).get_account())
    assert (
        asyncio.run(
            RobinhoodMCPGateway(TwoAgentic(), account_number="b").account_number()
        )
        == "b"
    )


def test_robinhood_gateway_parses_quotes_and_tradability_payloads():
    transport = FakeTransport()
    gateway = RobinhoodMCPGateway(transport, account_number=ACCT)

    quotes = asyncio.run(gateway.get_equity_quotes(["aapl"]))
    tradability = asyncio.run(gateway.get_equity_tradability(["aapl", "zzzz"]))

    assert (
        quotes[0].symbol,
        quotes[0].bid_price,
        quotes[0].ask_price,
        quotes[0].previous_close,
    ) == ("AAPL", 189.9, 190.1, 188.5)
    assert tradability[0].state == "tradable"
    assert (
        tradability[1].state == "not_tradable" and tradability[1].reason == "inactive"
    )
    assert transport.calls == [
        ("get_equity_quotes", {"symbols": ["AAPL"]}),
        (
            "get_equity_tradability",
            {"account_number": ACCT, "symbols": ["AAPL", "ZZZZ"]},
        ),
    ]


def test_robinhood_gateway_parses_order_snapshot_payload():
    transport = FakeTransport()
    gateway = RobinhoodMCPGateway(transport, account_number=ACCT)
    proposal = limit_buy(
        execution={"broker_order_id": ORDER_ID, "status": "submitted", "raw": {}}
    )

    snapshot = asyncio.run(gateway.get_equity_order(proposal))

    assert snapshot.broker_order_id == ORDER_ID
    assert snapshot.status == "filled"
    assert snapshot.filled_quantity == 2
    assert snapshot.average_fill_price == 101.25
    assert transport.calls[-1] == (
        "get_equity_orders",
        {"account_number": ACCT, "order_id": ORDER_ID},
    )


def test_http_mcp_transport_posts_tools_call_and_unwraps_structured_content():
    captured = {}

    class FakeHTTPTransport(HTTPMCPTransport):
        def _post_json(self, payload):
            captured["payload"] = payload
            captured["token"] = self.access_token
            return {
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": {
                    "structuredContent": {
                        "quotes": [{"symbol": "AAPL", "last_trade_price": "190"}],
                    }
                },
            }

    transport = FakeHTTPTransport("https://example.test/mcp", access_token="secret")

    result = asyncio.run(
        transport.call_tool("get_equity_quotes", {"symbols": ["AAPL"]})
    )

    assert captured["payload"]["method"] == "tools/call"
    assert captured["payload"]["params"] == {
        "name": "get_equity_quotes",
        "arguments": {"symbols": ["AAPL"]},
    }
    assert captured["token"] == "secret"
    assert result["quotes"][0]["symbol"] == "AAPL"


def test_http_mcp_transport_unwraps_text_json_content():
    class FakeHTTPTransport(HTTPMCPTransport):
        def _post_json(self, payload):
            return {
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {"order_id": "rh_order_1", "status": "submitted"}
                            ),
                        }
                    ]
                }
            }

    result = asyncio.run(
        FakeHTTPTransport("https://example.test/mcp").call_tool(
            "place_equity_order", {}
        )
    )

    assert result == {"order_id": "rh_order_1", "status": "submitted"}


def test_broker_factory_defaults_to_mock_and_can_build_mcp(monkeypatch):
    monkeypatch.delenv("TRADING_PLATFORM_BROKER_GATEWAY", raising=False)
    assert isinstance(build_broker_gateway_from_env(), MockRobinhoodGateway)

    monkeypatch.setenv("TRADING_PLATFORM_BROKER_GATEWAY", "robinhood_mcp")
    monkeypatch.setenv("ROBINHOOD_MCP_ENDPOINT", "https://example.test/mcp")
    monkeypatch.setenv("ROBINHOOD_MCP_TOKEN", "token")
    gateway = build_broker_gateway_from_env()

    assert isinstance(gateway, RobinhoodMCPGateway)
    assert gateway.transport.endpoint == "https://example.test/mcp"
    assert gateway.transport.access_token == "token"
