from __future__ import annotations

from abc import ABC, abstractmethod
import json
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
    """Robinhood Trading MCP adapter skeleton.

    This class owns Robinhood-specific tool names and payload shapes. It expects
    a transport that can call MCP tools against Robinhood's Trading MCP server.
    """

    MCP_ENDPOINT = "https://agent.robinhood.com/mcp/trading"
    # Every tool this adapter calls; ``python -m trading_platform_api.mcp_check`` compares
    # it with the server's tools/list before the adapter is trusted with orders.
    TOOL_NAMES = ("get_accounts", "get_portfolio", "get_equity_quotes", "get_equity_tradability",
                  "review_equity_order", "place_equity_order", "cancel_equity_order", "get_order")

    def __init__(self, transport: MCPTransport):
        self.transport = transport

    async def get_account(self) -> AccountState:
        raw = await self.transport.call_tool("get_accounts", {})
        payload = self._first_payload(raw, "accounts")
        return AccountState(
            buying_power=self._float(payload, "buying_power", "buyingPower"),
            cash=self._float(payload, "cash", "cash_balance", "cashBalance"),
            equity=self._float(payload, "equity", "portfolio_value", "portfolioValue"),
        )

    async def get_positions(self) -> list[PortfolioPosition]:
        raw = await self.transport.call_tool("get_portfolio", {})
        items = raw.get("positions") or raw.get("results") or raw.get("portfolio") or []
        if isinstance(items, dict):
            items = items.get("positions") or items.get("results") or []
        positions: list[PortfolioPosition] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            symbol = str(item.get("symbol") or item.get("instrument_symbol") or item.get("ticker") or "").strip()
            if not symbol:
                continue
            positions.append(
                PortfolioPosition(
                    symbol=symbol.upper(),
                    quantity=self._float(item, "quantity", "shares", "qty"),
                    average_price=self._float(item, "average_price", "average_buy_price", "avgPrice"),
                )
            )
        return positions

    async def get_equity_quotes(self, symbols: list[str]) -> list[EquityQuote]:
        normalized = self._normalize_symbols(symbols)
        raw = await self.transport.call_tool("get_equity_quotes", {"symbols": normalized})
        items = raw.get("quotes") or raw.get("results") or raw.get("items") or []
        if isinstance(items, dict):
            items = [items]
        quotes: list[EquityQuote] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            symbol = str(item.get("symbol") or item.get("ticker") or "").strip().upper()
            if not symbol:
                continue
            quotes.append(
                EquityQuote(
                    symbol=symbol,
                    bid_price=self._optional_float(item, "bid_price", "bid", "bidPrice"),
                    ask_price=self._optional_float(item, "ask_price", "ask", "askPrice"),
                    last_trade_price=self._optional_float(item, "last_trade_price", "last", "lastPrice", "mark_price"),
                    previous_close=self._optional_float(item, "previous_close", "previousClose"),
                    raw=item,
                )
            )
        return quotes

    async def get_equity_tradability(self, symbols: list[str]) -> list[EquityTradability]:
        normalized = self._normalize_symbols(symbols)
        raw = await self.transport.call_tool("get_equity_tradability", {"symbols": normalized})
        items = raw.get("tradability") or raw.get("results") or raw.get("items") or []
        if isinstance(items, dict):
            items = [items]
        results: list[EquityTradability] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            symbol = str(item.get("symbol") or item.get("ticker") or "").strip().upper()
            if not symbol:
                continue
            raw_state = str(item.get("state") or item.get("tradability") or item.get("status") or "").lower()
            tradable = item.get("tradable")
            state = self._tradability_state(raw_state, tradable)
            results.append(
                EquityTradability(
                    symbol=symbol,
                    state=state,
                    reason=item.get("reason") or item.get("message"),
                    raw=item,
                )
            )
        return results

    async def review_equity_order(self, proposal: OrderProposal) -> BrokerReview:
        raw = await self.transport.call_tool("review_equity_order", self._equity_order_args(proposal))
        return self._parse_review(raw)

    async def place_equity_order(self, proposal: OrderProposal) -> ExecutionReceipt:
        raw = await self.transport.call_tool("place_equity_order", self._equity_order_args(proposal))
        broker_order_id = str(
            raw.get("order_id")
            or raw.get("id")
            or raw.get("broker_order_id")
            or f"rh_pending_{proposal.id}"
        )
        return ExecutionReceipt(
            broker_order_id=broker_order_id,
            status=str(raw.get("status") or "submitted"),
            raw=raw,
        )

    async def cancel_equity_order(self, broker_order_id: str) -> ExecutionReceipt:
        raw = await self.transport.call_tool("cancel_equity_order", {"order_id": broker_order_id})
        return ExecutionReceipt(
            broker_order_id=str(raw.get("order_id") or raw.get("id") or raw.get("broker_order_id") or broker_order_id),
            status=str(raw.get("status") or "cancelled"),
            raw=raw,
        )

    async def get_equity_order(self, proposal: OrderProposal) -> BrokerOrderSnapshot:
        if not proposal.execution:
            raise ValueError("proposal has no broker order")
        raw = await self.transport.call_tool("get_order", {"order_id": proposal.execution.broker_order_id})
        status = self._broker_order_status(str(raw.get("status") or raw.get("state") or "submitted"))
        return BrokerOrderSnapshot(
            broker_order_id=str(raw.get("order_id") or raw.get("id") or raw.get("broker_order_id") or proposal.execution.broker_order_id),
            proposal_id=proposal.id,
            symbol=str(raw.get("symbol") or proposal.symbol).upper(),
            side=proposal.side,
            status=status,
            submitted_quantity=self._optional_float(raw, "submitted_quantity", "quantity", "qty") or proposal.quantity,
            filled_quantity=self._optional_float(raw, "filled_quantity", "filled_qty", "cumulative_quantity") or 0.0,
            average_fill_price=self._optional_float(raw, "average_fill_price", "avg_fill_price", "average_price"),
            raw=raw,
        )

    def _equity_order_args(self, proposal: OrderProposal) -> dict[str, Any]:
        if proposal.order_type == OrderType.LIMIT and proposal.limit_price is None:
            raise ValueError("limit orders require limit_price")
        args: dict[str, Any] = {
            "symbol": proposal.symbol.upper(),
            "side": proposal.side.value,
            "quantity": proposal.quantity,
            "order_type": proposal.order_type.value,
        }
        if proposal.limit_price is not None:
            args["limit_price"] = proposal.limit_price
        return args

    def _parse_review(self, raw: dict[str, Any]) -> BrokerReview:
        warnings = raw.get("warnings") or raw.get("messages") or []
        if isinstance(warnings, str):
            warnings = [warnings]
        estimated_notional = raw.get("estimated_notional") or raw.get("notional")
        return BrokerReview(
            approved=bool(raw.get("approved", raw.get("ok", True))),
            warnings=[str(warning) for warning in warnings],
            estimated_notional=float(estimated_notional) if estimated_notional is not None else None,
            raw=raw,
        )

    def _first_payload(self, raw: dict[str, Any], list_key: str) -> dict[str, Any]:
        items = raw.get(list_key)
        if isinstance(items, list) and items:
            first = items[0]
            return first if isinstance(first, dict) else {}
        return raw

    def _float(self, payload: dict[str, Any], *keys: str) -> float:
        for key in keys:
            value = payload.get(key)
            if value is not None:
                return float(value)
        return 0.0

    def _optional_float(self, payload: dict[str, Any], *keys: str) -> float | None:
        for key in keys:
            value = payload.get(key)
            if value is not None:
                return float(value)
        return None

    def _normalize_symbols(self, symbols: list[str]) -> list[str]:
        normalized = []
        for symbol in symbols:
            parsed = symbol.strip().upper()
            if parsed:
                normalized.append(parsed)
        if not normalized:
            raise ValueError("at least one symbol is required")
        return normalized

    def _tradability_state(self, raw_state: str, tradable: Any) -> TradabilityState:
        if isinstance(tradable, bool):
            return TradabilityState.TRADABLE if tradable else TradabilityState.NOT_TRADABLE
        if raw_state in {"tradable", "tradeable", "active", "ok"}:
            return TradabilityState.TRADABLE
        if raw_state in {"not_tradable", "not_tradeable", "inactive", "halted", "blocked"}:
            return TradabilityState.NOT_TRADABLE
        return TradabilityState.UNKNOWN

    def _broker_order_status(self, raw_status: str) -> BrokerOrderStatus:
        normalized = raw_status.lower()
        if normalized in {"filled", "executed"}:
            return BrokerOrderStatus.FILLED
        if normalized in {"partially_filled", "partial", "part_filled"}:
            return BrokerOrderStatus.PARTIALLY_FILLED
        if normalized in {"cancelled", "canceled"}:
            return BrokerOrderStatus.CANCELLED
        if normalized in {"rejected"}:
            return BrokerOrderStatus.REJECTED
        if normalized in {"failed", "error"}:
            return BrokerOrderStatus.FAILED
        if normalized in {"pending", "queued"}:
            return BrokerOrderStatus.PENDING
        return BrokerOrderStatus.SUBMITTED
