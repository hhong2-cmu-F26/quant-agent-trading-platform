from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from datetime import UTC
from decimal import Decimal
from itertools import count
from typing import Any, Protocol

from .models import (
    AccountState,
    BrokerOrderSnapshot,
    BrokerOrderStatus,
    BrokerReview,
    EquityQuote,
    EquityTradability,
    ExecutionReceipt,
    OrderProposal,
    OrderType,
    PortfolioPosition,
    TradabilityState,
)


class BrokerGateway(ABC):
    @abstractmethod
    async def get_account(self) -> AccountState:
        raise NotImplementedError

    @abstractmethod
    async def get_positions(self) -> list[PortfolioPosition]:
        raise NotImplementedError

    @abstractmethod
    async def get_equity_quotes(self, symbols: list[str]) -> list[EquityQuote]:
        raise NotImplementedError

    @abstractmethod
    async def get_equity_tradability(self, symbols: list[str]) -> list[EquityTradability]:
        raise NotImplementedError

    @abstractmethod
    async def review_equity_order(self, proposal: OrderProposal) -> BrokerReview:
        raise NotImplementedError

    @abstractmethod
    async def place_equity_order(self, proposal: OrderProposal) -> ExecutionReceipt:
        raise NotImplementedError

    @abstractmethod
    async def cancel_equity_order(self, broker_order_id: str) -> ExecutionReceipt:
        raise NotImplementedError

    @abstractmethod
    async def get_equity_order(self, proposal: OrderProposal) -> BrokerOrderSnapshot:
        raise NotImplementedError


class MockRobinhoodGateway(BrokerGateway):
    """Development adapter with Robinhood-like review/place boundaries."""

    def __init__(
        self,
        account: AccountState | None = None,
        positions: list[PortfolioPosition] | None = None,
        order_snapshots: dict[str, BrokerOrderSnapshot] | None = None,
    ):
        self.account = account or AccountState(buying_power=100_000, cash=100_000, equity=100_000)
        self.positions = positions or []
        self.order_snapshots = order_snapshots or {}

    async def get_account(self) -> AccountState:
        return self.account

    async def get_positions(self) -> list[PortfolioPosition]:
        return self.positions

    async def get_equity_quotes(self, symbols: list[str]) -> list[EquityQuote]:
        return [
            EquityQuote(
                symbol=symbol.strip().upper(),
                bid_price=99.95,
                ask_price=100.05,
                last_trade_price=100.0,
                previous_close=99.5,
                raw={"adapter": "mock_robinhood"},
            )
            for symbol in self._normalize_symbols(symbols)
        ]

    async def get_equity_tradability(self, symbols: list[str]) -> list[EquityTradability]:
        return [
            EquityTradability(
                symbol=symbol,
                state=TradabilityState.NOT_TRADABLE if symbol in {"ZZZZ"} else TradabilityState.TRADABLE,
                reason="mock unavailable symbol" if symbol in {"ZZZZ"} else None,
                raw={"adapter": "mock_robinhood"},
            )
            for symbol in self._normalize_symbols(symbols)
        ]

    async def review_equity_order(self, proposal: OrderProposal) -> BrokerReview:
        estimated_notional = None
        warnings: list[str] = []
        if proposal.limit_price is not None:
            estimated_notional = proposal.limit_price * proposal.quantity
        if proposal.symbol.upper() in {"GME", "AMC"}:
            warnings.append("high volatility symbol")
        return BrokerReview(
            approved=True,
            warnings=warnings,
            estimated_notional=estimated_notional,
            raw={"adapter": "mock_robinhood"},
        )

    async def place_equity_order(self, proposal: OrderProposal) -> ExecutionReceipt:
        return ExecutionReceipt(
            broker_order_id=f"mock_{proposal.id}",
            status="submitted",
            raw={"adapter": "mock_robinhood"},
        )

    async def cancel_equity_order(self, broker_order_id: str) -> ExecutionReceipt:
        return ExecutionReceipt(
            broker_order_id=broker_order_id,
            status="cancelled",
            raw={"adapter": "mock_robinhood"},
        )

    async def get_equity_order(self, proposal: OrderProposal) -> BrokerOrderSnapshot:
        if not proposal.execution:
            raise ValueError("proposal has no broker order")
        snapshot = self.order_snapshots.get(proposal.execution.broker_order_id)
        if snapshot:
            return snapshot
        return BrokerOrderSnapshot(
            broker_order_id=proposal.execution.broker_order_id,
            proposal_id=proposal.id,
            symbol=proposal.symbol,
            side=proposal.side,
            status=BrokerOrderStatus.SUBMITTED,
            submitted_quantity=proposal.quantity,
            filled_quantity=0,
            raw={"adapter": "mock_robinhood"},
        )

    def _normalize_symbols(self, symbols: list[str]) -> list[str]:
        normalized = []
        for symbol in symbols:
            parsed = symbol.strip().upper()
            if parsed:
                normalized.append(parsed)
        return normalized


class MCPTransport(Protocol):
    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]: ...


class MCPTransportError(RuntimeError):
    pass


class MCPAuthError(MCPTransportError):
    """The server answered 401: no credentials, or ones it no longer accepts."""


class _SessionExpired(Exception):
    pass


class HTTPMCPTransport:
    """Streamable HTTP MCP client (see ``mcp_client``) that calls tools for the gateway.

    The Robinhood gateway owns tool names and payload normalization; this transport
    manages the session, sends `tools/call` requests and unwraps common MCP result
    shapes into dictionaries for the gateway parser. Authentication is a static bearer
    token or a ``token_provider`` (e.g. ``OAuthRefreshTokenProvider``), which is asked
    for a fresh token once if the server answers 401.
    """

    _ids = count(1)

    def __init__(self, endpoint: str, access_token: str | None = None, timeout_seconds: float = 30.0,
                 token_provider: Any | None = None, http_client: Any | None = None,
                 client_name: str = "quant-agent-trading-platform", client_version: str = "0.1.0"):
        self.endpoint = endpoint
        self._static_token = access_token
        self.token_provider = token_provider
        self.timeout_seconds = timeout_seconds
        self.client_info = {"name": client_name, "version": client_version}
        self._http = http_client
        self.session_id: str | None = None
        self.protocol_version: str | None = None
        self.server_info: dict[str, Any] = {}
        self._initialized = False
        import threading

        self._lock = threading.RLock()

    @property
    def access_token(self) -> str | None:
        return self.token_provider.token() if self.token_provider is not None else self._static_token

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        import asyncio

        payload = {
            "jsonrpc": "2.0",
            "id": next(self._ids),
            "method": "tools/call",
            "params": {
                "name": tool_name,
                "arguments": arguments,
            },
        }
        raw = await asyncio.to_thread(self._post_json, payload)
        if "error" in raw:
            raise MCPTransportError(str(raw["error"]))
        result = raw.get("result", raw)
        if isinstance(result, dict) and result.get("isError"):
            raise MCPTransportError(f"tool {tool_name} failed: {self._unwrap_result(result)}")
        return self._unwrap_result(result)

    async def list_tools(self) -> list[dict[str, Any]]:
        """The server's tool catalogue, to check the names the gateway calls."""
        import asyncio

        raw = await asyncio.to_thread(self._post_json, {"jsonrpc": "2.0", "id": next(self._ids),
                                                         "method": "tools/list", "params": {}})
        if "error" in raw:
            raise MCPTransportError(str(raw["error"]))
        return list((raw.get("result") or {}).get("tools") or [])

    # -- session ------------------------------------------------------------------

    def _post_json(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if not self._initialized:
                self._initialize()
            try:
                return self._exchange(payload)
            except _SessionExpired:
                self._reset_session()
                self._initialize()
                return self._exchange(payload)

    def _initialize(self) -> None:
        from .mcp_client import PROTOCOL_VERSION

        reply = self._exchange({"jsonrpc": "2.0", "id": next(self._ids), "method": "initialize", "params": {
            "protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": self.client_info}})
        if "error" in reply:
            raise MCPTransportError(f"MCP initialize failed: {reply['error']}")
        result = reply.get("result") or {}
        self.protocol_version = result.get("protocolVersion") or PROTOCOL_VERSION
        self.server_info = result.get("serverInfo") or {}
        self._exchange({"jsonrpc": "2.0", "method": "notifications/initialized"}, expect_reply=False)
        self._initialized = True

    def _reset_session(self) -> None:
        self.session_id = None
        self.protocol_version = None
        self._initialized = False

    def close(self) -> None:
        """End the server session (servers may refuse; that is not an error)."""
        with self._lock:
            if self.session_id:
                try:
                    self._client().request("DELETE", self.endpoint, headers=self._headers())
                except Exception:  # noqa: BLE001
                    pass
            self._reset_session()

    def _client(self):
        if self._http is None:
            import httpx

            self._http = httpx.Client(timeout=self.timeout_seconds)
        return self._http

    def _headers(self) -> dict[str, str]:
        headers = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
        token = self.access_token
        if token:
            headers["authorization"] = f"Bearer {token}"
        if self.session_id:
            headers["mcp-session-id"] = self.session_id
        if self.protocol_version:
            headers["mcp-protocol-version"] = self.protocol_version
        return headers

    def _exchange(self, message: dict[str, Any], expect_reply: bool = True) -> dict[str, Any]:
        from .mcp_client import find_response, parse_sse_messages

        body = json.dumps(message)
        response = self._client().post(self.endpoint, content=body, headers=self._headers())
        if response.status_code == 401 and self.token_provider is not None:
            self.token_provider.invalidate()
            response = self._client().post(self.endpoint, content=body, headers=self._headers())
        if response.status_code == 404 and self.session_id and message.get("method") != "initialize":
            raise _SessionExpired()
        if response.status_code == 401:
            hint = ("no access token is configured" if self._static_token is None and self.token_provider is None
                    else "the server refused the access token")
            raise MCPAuthError(f"MCP server needs authorization ({hint}). Sign in once with "
                               "python -m trading_platform_api.mcp_login")
        if response.status_code >= 400:
            raise MCPTransportError(f"MCP HTTP {response.status_code} for {message.get('method')}")
        session_id = response.headers.get("mcp-session-id")
        if session_id:
            self.session_id = session_id
        if not expect_reply:
            return {}
        content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
        text = response.text
        if not text:
            raise MCPTransportError(f"MCP server sent an empty reply to {message.get('method')}")
        if content_type == "text/event-stream":
            reply = find_response(parse_sse_messages(text), message.get("id"))
            if reply is None:
                raise MCPTransportError(f"MCP event stream held no reply to {message.get('method')}")
            return reply
        parsed = json.loads(text)
        if isinstance(parsed, list):
            parsed = find_response([parsed], message.get("id")) or {}
        if not isinstance(parsed, dict):
            raise MCPTransportError("MCP response must be a JSON object")
        return parsed

    def _unwrap_result(self, result: Any) -> dict[str, Any]:
        if isinstance(result, dict):
            if isinstance(result.get("structuredContent"), dict):
                return result["structuredContent"]
            if isinstance(result.get("structured_content"), dict):
                return result["structured_content"]
            content = result.get("content")
            if isinstance(content, list) and content:
                first = content[0]
                if isinstance(first, dict):
                    if isinstance(first.get("json"), dict):
                        return first["json"]
                    if isinstance(first.get("text"), str):
                        try:
                            parsed = json.loads(first["text"])
                        except json.JSONDecodeError:
                            return {"text": first["text"]}
                        if isinstance(parsed, dict):
                            return parsed
                return {"content": content}
            return result
        raise MCPTransportError("MCP tool result must be a JSON object")


class RobinhoodMCPGateway(BrokerGateway):
    """Adapter for Robinhood's Trading MCP server.

    Shapes checked against the live server (robinhood-trading 1.21.1, 2026-12-06):
    every reply is ``{"data": ..., "guide": ...}``; account-level tools need the
    ``account_number`` of the one account open to agents (``agentic_allowed``);
    ``review_equity_order`` reports broker alerts in ``order_checks``; and
    ``place_equity_order`` may send the order to the customer to approve in the
    Robinhood app (``customer_approval_required``) rather than placing it at once.
    """

    MCP_ENDPOINT = "https://agent.robinhood.com/mcp/trading"
    # Every tool this adapter calls; ``python -m trading_platform_api.mcp_check`` compares
    # it with the server's tools/list before the adapter is trusted with orders.
    TOOL_NAMES = ("get_accounts", "get_portfolio", "get_equity_positions", "get_equity_quotes",
                  "get_equity_tradability", "review_equity_order", "place_equity_order", "cancel_equity_order",
                  "get_equity_orders")
    _UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
    _ORDER_STATES = {
        "new": BrokerOrderStatus.PENDING, "queued": BrokerOrderStatus.PENDING,
        "unconfirmed": BrokerOrderStatus.PENDING, "pending_approval": BrokerOrderStatus.PENDING,
        "confirmed": BrokerOrderStatus.SUBMITTED, "partially_filled": BrokerOrderStatus.PARTIALLY_FILLED,
        "filled": BrokerOrderStatus.FILLED, "cancelled": BrokerOrderStatus.CANCELLED,
        "canceled": BrokerOrderStatus.CANCELLED, "voided": BrokerOrderStatus.CANCELLED,
        "partially_filled_rest_cancelled": BrokerOrderStatus.CANCELLED, "rejected": BrokerOrderStatus.REJECTED,
        "failed": BrokerOrderStatus.FAILED, "locate_failed": BrokerOrderStatus.FAILED,
    }

    def __init__(self, transport: MCPTransport, account_number: str | None = None):
        self.transport = transport
        self._account_number = account_number

    # -- reads --------------------------------------------------------------------

    async def account_number(self) -> str:
        """The configured account, else the single account Robinhood opens to agents."""
        if self._account_number:
            return self._account_number
        accounts = (await self._call("get_accounts", {})).get("accounts") or []
        agentic = [a for a in accounts if isinstance(a, dict) and a.get("agentic_allowed")
                   and not a.get("deactivated") and a.get("account_number")]
        if len(agentic) != 1:
            raise MCPTransportError(f"expected exactly one Robinhood account open to agents (agentic_allowed), "
                                    f"found {len(agentic)}; set ROBINHOOD_MCP_ACCOUNT_NUMBER")
        self._account_number = str(agentic[0]["account_number"])
        return self._account_number

    async def get_account(self) -> AccountState:
        data = await self._call("get_portfolio", {"account_number": await self.account_number()})
        buying_power = data.get("buying_power")
        if isinstance(buying_power, dict):
            buying_power = buying_power.get("buying_power")
        return AccountState(buying_power=self._num(buying_power) or 0.0, cash=self._num(data.get("cash")) or 0.0,
                            equity=self._num(data.get("total_value")) or 0.0)

    async def get_positions(self) -> list[PortfolioPosition]:
        account, cursor, positions = await self.account_number(), None, []
        for _ in range(50):  # pages
            args = {"account_number": account, **({"cursor": cursor} if cursor else {})}
            data = await self._call("get_equity_positions", args)
            for item in data.get("positions") or []:
                symbol = str(item.get("symbol") or "").strip().upper() if isinstance(item, dict) else ""
                quantity = self._num(item.get("quantity")) if symbol else None
                if symbol and quantity:
                    positions.append(PortfolioPosition(symbol=symbol, quantity=quantity,
                                                       average_price=self._num(item.get("average_buy_price")) or 0.0))
            cursor = data.get("next")
            if not cursor:
                break
        return positions

    async def get_equity_quotes(self, symbols: list[str]) -> list[EquityQuote]:
        data = await self._call("get_equity_quotes", {"symbols": self._normalize_symbols(symbols)})
        quotes = []
        for result in data.get("results") or []:
            if not isinstance(result, dict):
                continue
            quote = result.get("quote") if isinstance(result.get("quote"), dict) else result
            symbol = str(result.get("symbol") or quote.get("symbol") or "").strip().upper()
            if not symbol:
                continue
            close = result.get("close") if isinstance(result.get("close"), dict) else {}
            quotes.append(EquityQuote(
                symbol=symbol, bid_price=self._num(quote.get("bid_price")), ask_price=self._num(quote.get("ask_price")),
                last_trade_price=self._num(quote.get("last_trade_price")),
                previous_close=self._num(quote.get("previous_close")) or self._num(close.get("price")), raw=result))
        return quotes

    async def get_equity_tradability(self, symbols: list[str]) -> list[EquityTradability]:
        data = await self._call("get_equity_tradability", {"account_number": await self.account_number(),
                                                           "symbols": self._normalize_symbols(symbols)})
        results = []
        for item in data.get("results") or []:
            if not isinstance(item, dict) or not item.get("symbol"):
                continue
            tradeable = item.get("tradeable", item.get("tradable"))
            state = (TradabilityState.UNKNOWN if not isinstance(tradeable, bool)
                     else TradabilityState.TRADABLE if tradeable else TradabilityState.NOT_TRADABLE)
            results.append(EquityTradability(
                symbol=str(item["symbol"]).upper(), state=state,
                reason=None if tradeable else str(item.get("reason") or item.get("state") or "not tradeable"),
                raw=item))
        return results

    # -- orders -------------------------------------------------------------------

    async def review_equity_order(self, proposal: OrderProposal) -> BrokerReview:
        data = await self._call("review_equity_order", await self._equity_order_args(proposal))
        checks = data.get("order_checks") or {}
        warnings = []
        if checks:  # any broker alert blocks automatic submission
            alerts = checks if isinstance(checks, list) else [checks]
            warnings = [str(a.get("alertType") or a) if isinstance(a, dict) else str(a) for a in alerts]
        quote = data.get("quote_data") if isinstance(data.get("quote_data"), dict) else {}
        reference = proposal.limit_price or self._num(
            quote.get("ask_price" if proposal.side.value == "buy" else "bid_price")) or self._num(
            quote.get("last_trade_price"))
        if data.get("customer_approval_required"):
            reason = data.get("customer_approval_required_reason")
            warnings.append("customer approval required in the Robinhood app" + (f": {reason}" if reason else ""))
        return BrokerReview(approved=not checks, warnings=warnings,
                            estimated_notional=round(reference * proposal.quantity, 2) if reference else None, raw=data)

    async def place_equity_order(self, proposal: OrderProposal) -> ExecutionReceipt:
        # ref_id makes a retried call idempotent: one proposal can never place twice.
        data = await self._call("place_equity_order", {**await self._equity_order_args(proposal),
                                                       "ref_id": proposal.id})
        order = data.get("order") if isinstance(data.get("order"), dict) else data
        broker_order_id = str(order.get("id") or order.get("order_id") or f"rh_ref_{proposal.id}")
        status = order.get("state") or order.get("status") or (
            "pending_approval" if data.get("customer_approval_required") else "submitted")
        return ExecutionReceipt(broker_order_id=broker_order_id, status=str(status), raw=data)

    async def cancel_equity_order(self, broker_order_id: str) -> ExecutionReceipt:
        data = await self._call("cancel_equity_order", {"account_number": await self.account_number(),
                                                        "order_id": broker_order_id})
        return ExecutionReceipt(broker_order_id=str(data.get("id") or data.get("order_id") or broker_order_id),
                                status=str(data.get("state") or data.get("status") or "cancel_requested"), raw=data)

    async def get_equity_order(self, proposal: OrderProposal) -> BrokerOrderSnapshot:
        if not proposal.execution:
            raise ValueError("proposal has no broker order")
        account, broker_order_id = await self.account_number(), proposal.execution.broker_order_id
        order = None
        if self._UUID.match(broker_order_id):
            orders = (await self._call("get_equity_orders", {"account_number": account,
                                                             "order_id": broker_order_id})).get("orders") or []
            order = orders[0] if orders else None
        if order is None:
            # An order sent for approval gets its id once the customer approves it: find it
            # among this symbol's agent-initiated orders created since the proposal.
            listed = (await self._call("get_equity_orders", {
                "account_number": account, "symbol": proposal.symbol.upper(), "agent_initiated": True,
                "created_at_gte": proposal.created_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            })).get("orders") or []
            matches = [o for o in listed if isinstance(o, dict) and o.get("side") == proposal.side.value
                       and self._num(o.get("quantity")) == float(proposal.quantity)]
            order = matches[-1] if matches else None  # newest first: the last is the earliest
        if order is None:
            return BrokerOrderSnapshot(broker_order_id=broker_order_id, proposal_id=proposal.id,
                                       symbol=proposal.symbol.upper(), side=proposal.side,
                                       status=BrokerOrderStatus.PENDING, submitted_quantity=proposal.quantity,
                                       raw={"note": "no matching Robinhood order yet (awaiting approval?)"})
        return BrokerOrderSnapshot(
            broker_order_id=str(order.get("id") or broker_order_id), proposal_id=proposal.id,
            symbol=str(order.get("symbol") or proposal.symbol).upper(), side=proposal.side,
            status=self._ORDER_STATES.get(str(order.get("state") or "").lower(), BrokerOrderStatus.SUBMITTED),
            submitted_quantity=self._num(order.get("quantity")) or proposal.quantity,
            filled_quantity=self._num(order.get("cumulative_quantity")) or 0.0,
            average_fill_price=self._num(order.get("average_price")), raw=order)

    # -- helpers ------------------------------------------------------------------

    async def _call(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        raw = await self.transport.call_tool(tool_name, arguments)
        data = raw.get("data", raw) if isinstance(raw, dict) else raw
        return data if isinstance(data, dict) else {}

    async def _equity_order_args(self, proposal: OrderProposal) -> dict[str, Any]:
        if proposal.order_type == OrderType.LIMIT and proposal.limit_price is None:
            raise ValueError("limit orders require limit_price")
        args: dict[str, Any] = {
            "account_number": await self.account_number(), "symbol": proposal.symbol.upper(),
            "side": proposal.side.value, "type": proposal.order_type.value,
            "quantity": self._decimal(proposal.quantity), "time_in_force": "gfd", "market_hours": "regular_hours",
        }
        if proposal.limit_price is not None:
            args["limit_price"] = self._decimal(proposal.limit_price)
        return args

    @staticmethod
    def _decimal(value: float) -> str:
        return format(Decimal(str(value)).normalize(), "f")

    @staticmethod
    def _num(value: Any) -> float | None:
        if value is None or value == "":
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _normalize_symbols(symbols: list[str]) -> list[str]:
        normalized = [s.strip().upper() for s in symbols if s.strip()]
        if not normalized:
            raise ValueError("at least one symbol is required")
        return normalized
