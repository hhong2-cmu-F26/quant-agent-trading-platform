from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from itertools import count
from typing import Any, Protocol

from .halt import HaltGuard
from ..trading.mandate import MandateRefusal, check_dispatch
from ..core.models import (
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
    ProtectiveOrderStatus,
    TradabilityState,
    TradeApproval,
)


@dataclass(frozen=True)
class ExitBracket:
    """A protective exit for a held position: one take-profit and one stop-loss leg."""

    symbol: str
    quantity: float
    take_profit_price: float
    stop_loss_price: float


@dataclass
class ProtectiveOrderUpdate:
    """What the broker says about a protective order now."""

    status: ProtectiveOrderStatus
    fill_price: float | None = None
    raw: dict[str, Any] = field(default_factory=dict)


_TERMINAL_ADVANCED_ORDER_STATES = {
    "filled",
    "cancelled",
    "canceled",
    "failed",
    "rejected",
    "voided",
}
_TERMINAL_ADVANCED_LEG_STATES = _TERMINAL_ADVANCED_ORDER_STATES | {
    "partially_filled_rest_cancelled"
}


def advanced_order_legs(group: dict) -> list[dict]:
    return [
        link.get("order") if isinstance(link.get("order"), dict) else link
        for link in group.get("advanced_order_links") or []
        if isinstance(link, dict)
    ]


def advanced_order_is_open(group: dict) -> bool:
    if str(group.get("state", "")).lower() in _TERMINAL_ADVANCED_ORDER_STATES:
        return False
    legs = advanced_order_legs(group)
    return len(legs) < 2 or any(
        str(leg.get("state", "")).lower() not in _TERMINAL_ADVANCED_LEG_STATES
        for leg in legs
    )


class BrokerGateway(ABC):
    broker_name = "mock"
    mandate_required = False
    halt_guard: HaltGuard | None = None

    def check_halt(self):
        (self.halt_guard or HaltGuard(broker=self.broker_name)).check()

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
    async def get_equity_tradability(
        self, symbols: list[str]
    ) -> list[EquityTradability]:
        raise NotImplementedError

    @abstractmethod
    async def review_equity_order(self, proposal: OrderProposal) -> BrokerReview:
        raise NotImplementedError

    async def place_equity_order(self, proposal: OrderProposal) -> ExecutionReceipt:
        self.check_halt()
        check_dispatch(self, proposal)
        return await self._place_equity_order(proposal)

    @abstractmethod
    async def _place_equity_order(self, proposal: OrderProposal) -> ExecutionReceipt:
        raise NotImplementedError

    @abstractmethod
    async def cancel_equity_order(self, broker_order_id: str) -> ExecutionReceipt:
        raise NotImplementedError

    @abstractmethod
    async def get_equity_order(self, proposal: OrderProposal) -> BrokerOrderSnapshot:
        raise NotImplementedError

    # -- optional capabilities: brokers without them keep these defaults ----------

    #: Whether the broker can hold a one-cancels-the-other exit (take-profit + stop-loss).
    supports_protective_orders = False

    async def review_protective_order(self, bracket: ExitBracket) -> BrokerReview:
        raise NotImplementedError("this broker holds no protective orders")

    async def place_protective_order(
        self, bracket: ExitBracket, ref_id: str
    ) -> ExecutionReceipt:
        raise NotImplementedError("this broker holds no protective orders")

    async def cancel_protective_order(self, broker_order_id: str) -> ExecutionReceipt:
        raise NotImplementedError("this broker holds no protective orders")

    async def get_protective_order(self, broker_order_id: str) -> ProtectiveOrderUpdate:
        raise NotImplementedError("this broker holds no protective orders")

    async def find_protective_order(
        self, since: datetime, ref_ids: set[str]
    ) -> str | None:
        """Broker ID of an exit matching one of the submitted references."""
        return None

    async def trade_approval_state(self, approval_id: str) -> str | None:
        return None

    async def trade_approvals_required(self) -> bool | None:
        """Whether orders wait for the customer's approval in the broker's app (None: no such step)."""
        return None

    async def list_trade_approvals(self) -> list[TradeApproval]:
        return []

    async def decline_trade_approval(self, approval_id: str) -> dict[str, Any]:
        raise NotImplementedError("this broker has no trade approvals")

    async def account_orders(self) -> list[dict]:
        """Account order book for gross exposure, including manual buys."""
        raise MandateRefusal("mandate.max_total_exposure: unavailable broker orders")

    async def list_agent_orders(self, since: datetime) -> list[dict[str, Any]] | None:
        """Every agent-initiated order since ``since``; None when the broker cannot list them."""
        return None

    async def realized_pnl(self, start: date, end: date) -> dict[str, Any] | None:
        """Realized gain over a window: ``{"total": float, "trade_count": int, "buckets": [...]}``."""
        return None

    async def pnl_trades(self, span: str = "3month") -> list[dict[str, Any]] | None:
        """Closed trades with realized gain, newest first; None when the broker cannot list them."""
        return None


class MockRobinhoodGateway(BrokerGateway):
    """Development adapter with Robinhood-like review/place boundaries."""

    def __init__(
        self,
        account: AccountState | None = None,
        positions: list[PortfolioPosition] | None = None,
        order_snapshots: dict[str, BrokerOrderSnapshot] | None = None,
    ):
        self.account = account or AccountState(
            buying_power=100_000, cash=100_000, equity=100_000
        )
        self.positions = positions or []
        self.order_snapshots = order_snapshots or {}
        self.placed: list[dict[str, Any]] = []
        self.protective: dict[str, ProtectiveOrderUpdate] = {}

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

    async def get_equity_tradability(
        self, symbols: list[str]
    ) -> list[EquityTradability]:
        return [
            EquityTradability(
                symbol=symbol,
                state=TradabilityState.NOT_TRADABLE
                if symbol in {"ZZZZ"}
                else TradabilityState.TRADABLE,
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

    async def _place_equity_order(self, proposal: OrderProposal) -> ExecutionReceipt:
        self.placed.append(
            {
                "id": f"mock_{proposal.id}",
                "symbol": proposal.symbol.upper(),
                "side": proposal.side.value,
                "quantity": str(proposal.quantity),
                "state": "confirmed",
                "created_at": datetime.now(UTC).isoformat(),
            }
        )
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

    supports_protective_orders = True

    async def review_protective_order(self, bracket: ExitBracket) -> BrokerReview:
        return BrokerReview(approved=True, raw={"adapter": "mock_robinhood"})

    async def place_protective_order(
        self, bracket: ExitBracket, ref_id: str
    ) -> ExecutionReceipt:
        broker_order_id = f"mock_oco_{ref_id}"
        self.protective.setdefault(
            broker_order_id, ProtectiveOrderUpdate(ProtectiveOrderStatus.ACTIVE)
        )
        return ExecutionReceipt(
            broker_order_id=broker_order_id,
            status="active",
            raw={"adapter": "mock_robinhood"},
        )

    async def cancel_protective_order(self, broker_order_id: str) -> ExecutionReceipt:
        self.protective[broker_order_id] = ProtectiveOrderUpdate(
            ProtectiveOrderStatus.CANCELLED
        )
        return ExecutionReceipt(
            broker_order_id=broker_order_id,
            status="cancelled",
            raw={"adapter": "mock_robinhood"},
        )

    async def get_protective_order(self, broker_order_id: str) -> ProtectiveOrderUpdate:
        return self.protective.get(
            broker_order_id, ProtectiveOrderUpdate(ProtectiveOrderStatus.ACTIVE)
        )

    async def account_orders(self):
        return list(self.placed)

    async def list_agent_orders(self, since: datetime) -> list[dict[str, Any]] | None:
        return [
            o for o in self.placed if datetime.fromisoformat(o["created_at"]) >= since
        ]

    def _normalize_symbols(self, symbols: list[str]) -> list[str]:
        normalized = []
        for symbol in symbols:
            parsed = symbol.strip().upper()
            if parsed:
                normalized.append(parsed)
        return normalized


class MCPTransport(Protocol):
    async def call_tool(
        self, tool_name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]: ...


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
    shapes into dictionaries for the gateway parser. ``auth`` is a static bearer
    token or a token provider (e.g. ``OAuthRefreshTokenProvider``), which is asked
    for a fresh token once if the server answers 401.
    """

    _ids = count(1)
    CLIENT_INFO = {"name": "quant-agent-trading-platform", "version": "0.1.0"}

    def __init__(
        self,
        endpoint: str,
        auth: str | Any | None = None,
        timeout_seconds: float = 30.0,
        http_client: Any | None = None,
    ):
        self.endpoint = endpoint
        self.before_equity_send: Callable[[], None] = lambda: None
        self._static_token = auth if isinstance(auth, str) else None
        self.token_provider = None if isinstance(auth, str) else auth
        self.timeout_seconds = timeout_seconds
        self.client_info = dict(self.CLIENT_INFO)
        self._http = http_client
        self.session_id: str | None = None
        self.protocol_version: str | None = None
        self.server_info: dict[str, Any] = {}
        self._initialized = False
        import threading

        self._lock = threading.RLock()

    @property
    def access_token(self) -> str | None:
        return (
            self.token_provider.token()
            if self.token_provider is not None
            else self._static_token
        )

    async def call_tool(
        self, tool_name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        import asyncio

        return await asyncio.to_thread(self.call_tool_sync, tool_name, arguments)

    def call_tool_sync(
        self, tool_name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        """``call_tool`` for synchronous callers, such as research tools inside a graph run."""
        payload = {
            "jsonrpc": "2.0",
            "id": next(self._ids),
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        }
        raw = self._post_json(payload)
        if "error" in raw:
            raise MCPTransportError(str(raw["error"]))
        result = raw.get("result", raw)
        if isinstance(result, dict) and result.get("isError"):
            raise MCPTransportError(
                f"tool {tool_name} failed: {self._unwrap_result(result)}"
            )
        return self._unwrap_result(result)

    async def list_tools(self) -> list[dict[str, Any]]:
        """The server's tool catalogue, to check the names the gateway calls."""
        import asyncio

        raw = await asyncio.to_thread(
            self._post_json,
            {
                "jsonrpc": "2.0",
                "id": next(self._ids),
                "method": "tools/list",
                "params": {},
            },
        )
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
                try:
                    return self._exchange(payload)
                except _SessionExpired as exc:
                    self._reset_session()
                    raise MCPTransportError(
                        f"MCP session expired again right after a new one started ({payload.get('method')})"
                    ) from exc

    def _initialize(self) -> None:
        from .mcp.client import PROTOCOL_VERSION

        reply = self._exchange(
            {
                "jsonrpc": "2.0",
                "id": next(self._ids),
                "method": "initialize",
                "params": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": self.client_info,
                },
            }
        )
        if "error" in reply:
            raise MCPTransportError(f"MCP initialize failed: {reply['error']}")
        result = reply.get("result") or {}
        self.protocol_version = result.get("protocolVersion") or PROTOCOL_VERSION
        self.server_info = result.get("serverInfo") or {}
        self._exchange(
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            expect_reply=False,
        )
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
                    self._client().request(
                        "DELETE", self.endpoint, headers=self._headers()
                    )
                except Exception:  # noqa: BLE001
                    pass
            self._reset_session()

    def _client(self):
        if self._http is None:
            import httpx

            self._http = httpx.Client(timeout=self.timeout_seconds)
        return self._http

    def _headers(self) -> dict[str, str]:
        headers = {
            "accept": "application/json, text/event-stream",
            "content-type": "application/json",
        }
        token = self.access_token
        if token:
            headers["authorization"] = f"Bearer {token}"
        if self.session_id:
            headers["mcp-session-id"] = self.session_id
        if self.protocol_version:
            headers["mcp-protocol-version"] = self.protocol_version
        return headers

    def _exchange(
        self, message: dict[str, Any], expect_reply: bool = True
    ) -> dict[str, Any]:
        response = self._post(message)
        self._check_status(response, message)
        session_id = response.headers.get("mcp-session-id")
        if session_id:
            self.session_id = session_id
        if not expect_reply:
            return {}
        return self._reply(response, message)

    def _post(self, message: dict[str, Any]) -> Any:
        """Recheck after session setup and credential refresh, including retries."""
        body = json.dumps(message)
        is_equity = message.get("params", {}).get("name") == "place_equity_order"

        def send():
            client = self._client()
            headers = self._headers()
            if is_equity:
                self.before_equity_send()
            return client.post(self.endpoint, content=body, headers=headers)

        response = send()
        if response.status_code == 401 and self.token_provider is not None:
            self.token_provider.invalidate()
            response = send()
        return response

    def _check_status(self, response: Any, message: dict[str, Any]) -> None:
        if (
            response.status_code == 404
            and self.session_id
            and message.get("method") != "initialize"
        ):
            raise _SessionExpired()
        if response.status_code == 401:
            hint = (
                "no access token is configured"
                if self._static_token is None and self.token_provider is None
                else "the server refused the access token"
            )
            raise MCPAuthError(
                f"MCP server needs authorization ({hint}). Sign in once with "
                "python -m trading_platform_api.broker.mcp.login"
            )
        if response.status_code >= 400:
            raise MCPTransportError(
                f"MCP HTTP {response.status_code} for {message.get('method')}"
            )

    @staticmethod
    def _reply(response: Any, message: dict[str, Any]) -> dict[str, Any]:
        """The JSON-RPC reply to ``message``, from a JSON body or an event stream."""
        from .mcp.client import find_response, parse_sse_messages

        content_type = (
            response.headers.get("content-type", "").split(";")[0].strip().lower()
        )
        text = response.text
        if not text:
            raise MCPTransportError(
                f"MCP server sent an empty reply to {message.get('method')}"
            )
        if content_type == "text/event-stream":
            reply = find_response(parse_sse_messages(text), message.get("id"))
            if reply is None:
                raise MCPTransportError(
                    f"MCP event stream held no reply to {message.get('method')}"
                )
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
                return self._unwrap_content(content)
            return result
        raise MCPTransportError("MCP tool result must be a JSON object")

    @staticmethod
    def _unwrap_content(content: list[Any]) -> dict[str, Any]:
        """A result's first content item as a dictionary: its JSON, or its text parsed."""
        first = content[0]
        if isinstance(first, dict) and isinstance(first.get("json"), dict):
            return first["json"]
        if isinstance(first, dict) and isinstance(first.get("text"), str):
            try:
                parsed = json.loads(first["text"])
            except json.JSONDecodeError:
                return {"text": first["text"]}
            if isinstance(parsed, dict):
                return parsed
        return {"content": content}


class RobinhoodMCPGateway(BrokerGateway):
    """Adapter for Robinhood's Trading MCP server.

    Shapes checked against the live server (robinhood-trading 1.21.1, 2026-12-06):
    every reply is ``{"data": ..., "guide": ...}``; account-level tools need the
    ``account_number`` of the one account open to agents (``agentic_allowed``);
    ``review_equity_order`` reports broker alerts in ``order_checks``; and
    ``place_equity_order`` may send the order to the customer to approve in the
    Robinhood app (``customer_approval_required``) rather than placing it at once.
    """

    broker_name = "robinhood_mcp"
    MCP_ENDPOINT = "https://agent.robinhood.com/mcp/trading"
    # Every tool this adapter calls; ``python -m trading_platform_api.broker.mcp.check`` compares
    # it with the server's tools/list before the adapter is trusted with orders.
    TOOL_NAMES = (
        "get_accounts",
        "get_portfolio",
        "get_equity_positions",
        "get_equity_quotes",
        "get_equity_tradability",
        "review_equity_order",
        "place_equity_order",
        "cancel_equity_order",
        "get_equity_orders",
    )
    _UUID = re.compile(
        r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
    )
    _ORDER_STATES = {
        "new": BrokerOrderStatus.PENDING,
        "queued": BrokerOrderStatus.PENDING,
        "unconfirmed": BrokerOrderStatus.PENDING,
        "pending_approval": BrokerOrderStatus.PENDING,
        "confirmed": BrokerOrderStatus.SUBMITTED,
        "partially_filled": BrokerOrderStatus.PARTIALLY_FILLED,
        "filled": BrokerOrderStatus.FILLED,
        "cancelled": BrokerOrderStatus.CANCELLED,
        "canceled": BrokerOrderStatus.CANCELLED,
        "voided": BrokerOrderStatus.CANCELLED,
        "partially_filled_rest_cancelled": BrokerOrderStatus.CANCELLED,
        "rejected": BrokerOrderStatus.REJECTED,
        "failed": BrokerOrderStatus.FAILED,
        "locate_failed": BrokerOrderStatus.FAILED,
    }

    def __init__(self, transport: MCPTransport, account_number: str | None = None):
        self.transport = transport
        if isinstance(transport, HTTPMCPTransport):
            transport.before_equity_send = self._check_send
        self._account_number = account_number
        self._account: dict[str, Any] | None = None
        # called with (tool name, reply) after each call; see reply_check.ReplyJournal
        self.reply_journal: Callable[[str, dict[str, Any]], None] | None = None

    # -- reads --------------------------------------------------------------------

    def _check_send(self):
        self.check_halt()
        check_dispatch(self)

    async def account_number(self) -> str:
        """The configured account, else the single account Robinhood opens to agents."""
        if self._account_number:
            return self._account_number
        return str((await self._agent_account())["account_number"])

    async def _agent_account(self) -> dict[str, Any]:
        if getattr(self, "_account", None):
            return self._account
        accounts = [
            a
            for a in (await self._call("get_accounts", {})).get("accounts") or []
            if isinstance(a, dict)
        ]
        if self._account_number:
            chosen = [
                a for a in accounts if a.get("account_number") == self._account_number
            ]
            if not chosen:
                raise MCPTransportError(
                    f"ROBINHOOD_MCP_ACCOUNT_NUMBER {self._account_number[:2]}*** is not "
                    "among this login's accounts"
                )
        else:
            chosen = [
                a
                for a in accounts
                if a.get("agentic_allowed")
                and not a.get("deactivated")
                and a.get("account_number")
            ]
            if len(chosen) != 1:
                raise MCPTransportError(
                    f"expected exactly one Robinhood account open to agents (agentic_allowed), "
                    f"found {len(chosen)}; set ROBINHOOD_MCP_ACCOUNT_NUMBER"
                )
        self._account = chosen[0]
        self._account_number = str(chosen[0]["account_number"])
        return self._account

    async def get_account(self) -> AccountState:
        data = await self._call(
            "get_portfolio", {"account_number": await self.account_number()}
        )
        buying_power = data.get("buying_power")
        if isinstance(buying_power, dict):
            buying_power = buying_power.get("buying_power")
        return AccountState(
            buying_power=self._num(buying_power) or 0.0,
            cash=self._num(data.get("cash")) or 0.0,
            equity=self._num(data.get("total_value")) or 0.0,
        )

    async def get_positions(self) -> list[PortfolioPosition]:
        account, cursor, positions = await self.account_number(), None, []
        for _ in range(50):  # pages
            args = {"account_number": account, **({"cursor": cursor} if cursor else {})}
            data = await self._call("get_equity_positions", args)
            if self.mandate_required and not isinstance(data.get("positions"), list):
                raise MandateRefusal(
                    "mandate.max_total_exposure: missing broker positions"
                )
            for item in data.get("positions") or []:
                symbol = (
                    str(item.get("symbol") or "").strip().upper()
                    if isinstance(item, dict)
                    else ""
                )
                quantity = self._num(item.get("quantity")) if symbol else None
                if self.mandate_required and (not symbol or quantity is None):
                    raise MandateRefusal(
                        "mandate.max_total_exposure: malformed broker position"
                    )
                if symbol and quantity:
                    positions.append(
                        PortfolioPosition(
                            symbol=symbol,
                            quantity=quantity,
                            average_price=self._num(item.get("average_buy_price"))
                            or 0.0,
                        )
                    )
            cursor = data.get("next")
            if not cursor:
                break
        if cursor and self.mandate_required:
            raise MandateRefusal(
                "mandate.max_total_exposure: incomplete broker positions"
            )
        return positions

    async def get_equity_quotes(self, symbols: list[str]) -> list[EquityQuote]:
        data = await self._call(
            "get_equity_quotes", {"symbols": self._normalize_symbols(symbols)}
        )
        quotes = []
        for result in data.get("results") or []:
            if not isinstance(result, dict):
                continue
            quote = (
                result.get("quote") if isinstance(result.get("quote"), dict) else result
            )
            symbol = (
                str(result.get("symbol") or quote.get("symbol") or "").strip().upper()
            )
            if not symbol:
                continue
            close = result.get("close") if isinstance(result.get("close"), dict) else {}
            quotes.append(
                EquityQuote(
                    symbol=symbol,
                    bid_price=self._num(quote.get("bid_price")),
                    ask_price=self._num(quote.get("ask_price")),
                    last_trade_price=self._num(quote.get("last_trade_price")),
                    previous_close=self._num(quote.get("previous_close"))
                    or self._num(close.get("price")),
                    raw=result,
                )
            )
        return quotes

    async def get_equity_tradability(
        self, symbols: list[str]
    ) -> list[EquityTradability]:
        data = await self._call(
            "get_equity_tradability",
            {
                "account_number": await self.account_number(),
                "symbols": self._normalize_symbols(symbols),
            },
        )
        results = []
        for item in data.get("results") or []:
            if not isinstance(item, dict) or not item.get("symbol"):
                continue
            tradeable = item.get("tradeable", item.get("tradable"))
            state = (
                TradabilityState.UNKNOWN
                if not isinstance(tradeable, bool)
                else TradabilityState.TRADABLE
                if tradeable
                else TradabilityState.NOT_TRADABLE
            )
            results.append(
                EquityTradability(
                    symbol=str(item["symbol"]).upper(),
                    state=state,
                    reason=None
                    if tradeable
                    else str(
                        item.get("reason") or item.get("state") or "not tradeable"
                    ),
                    raw=item,
                )
            )
        return results

    # -- orders -------------------------------------------------------------------

    async def review_equity_order(self, proposal: OrderProposal) -> BrokerReview:
        data = await self._call(
            "review_equity_order", await self._equity_order_args(proposal)
        )
        checks = data.get("order_checks") or {}
        warnings = []
        if checks:  # any broker alert blocks automatic submission
            alerts = checks if isinstance(checks, list) else [checks]
            warnings = [
                str(a.get("alertType") or a) if isinstance(a, dict) else str(a)
                for a in alerts
            ]
        quote = (
            data.get("quote_data") if isinstance(data.get("quote_data"), dict) else {}
        )
        reference = (
            proposal.limit_price
            or self._num(
                quote.get("ask_price" if proposal.side.value == "buy" else "bid_price")
            )
            or self._num(quote.get("last_trade_price"))
        )
        # customer_approval_required is not a warning: the customer's approval in the app is a
        # second human gate, not a problem with the order. It stays readable in ``raw``.
        return BrokerReview(
            approved=not checks,
            warnings=warnings,
            estimated_notional=round(reference * proposal.quantity, 2)
            if reference
            else None,
            raw=data,
        )

    async def _place_equity_order(self, proposal: OrderProposal) -> ExecutionReceipt:
        # ref_id makes a retried call idempotent: one proposal can never place twice.
        args = await self._equity_order_args(proposal)
        self.check_halt()
        check_dispatch(self, proposal)
        data = await self._call(
            "place_equity_order",
            {**args, "ref_id": proposal.id},
        )
        order = data.get("order") if isinstance(data.get("order"), dict) else data
        broker_order_id = str(
            order.get("id") or order.get("order_id") or f"rh_ref_{proposal.id}"
        )
        status = (
            order.get("state")
            or order.get("status")
            or (
                "pending_approval"
                if data.get("customer_approval_required")
                else "submitted"
            )
        )
        return ExecutionReceipt(
            broker_order_id=broker_order_id, status=str(status), raw=data
        )

    async def cancel_equity_order(self, broker_order_id: str) -> ExecutionReceipt:
        data = await self._call(
            "cancel_equity_order",
            {
                "account_number": await self.account_number(),
                "order_id": broker_order_id,
            },
        )
        return ExecutionReceipt(
            broker_order_id=str(
                data.get("id") or data.get("order_id") or broker_order_id
            ),
            status=str(data.get("state") or data.get("status") or "cancel_requested"),
            raw=data,
        )

    async def get_equity_order(self, proposal: OrderProposal) -> BrokerOrderSnapshot:
        if not proposal.execution:
            raise ValueError("proposal has no broker order")
        account, broker_order_id = (
            await self.account_number(),
            proposal.execution.broker_order_id,
        )
        order = None
        if self._UUID.match(broker_order_id):
            orders = (
                await self._call(
                    "get_equity_orders",
                    {"account_number": account, "order_id": broker_order_id},
                )
            ).get("orders") or []
            order = orders[0] if orders else None
        if order is None:
            # An order sent for approval gets its id once the customer approves it: find it
            # among this symbol's agent-initiated orders created since the proposal.
            listed = (
                await self._call(
                    "get_equity_orders",
                    {
                        "account_number": account,
                        "symbol": proposal.symbol.upper(),
                        "agent_initiated": True,
                        "created_at_gte": proposal.created_at.astimezone(UTC).strftime(
                            "%Y-%m-%dT%H:%M:%SZ"
                        ),
                    },
                )
            ).get("orders") or []
            matches = [
                o
                for o in listed
                if isinstance(o, dict)
                and o.get("side") == proposal.side.value
                and self._num(o.get("quantity")) == float(proposal.quantity)
            ]
            order = (
                matches[-1] if matches else None
            )  # newest first: the last is the earliest
        if order is None:
            return BrokerOrderSnapshot(
                broker_order_id=broker_order_id,
                proposal_id=proposal.id,
                symbol=proposal.symbol.upper(),
                side=proposal.side,
                status=BrokerOrderStatus.PENDING,
                submitted_quantity=proposal.quantity,
                raw={"note": "no matching Robinhood order yet (awaiting approval?)"},
            )
        return BrokerOrderSnapshot(
            broker_order_id=str(order.get("id") or broker_order_id),
            proposal_id=proposal.id,
            symbol=str(order.get("symbol") or proposal.symbol).upper(),
            side=proposal.side,
            status=self._ORDER_STATES.get(
                str(order.get("state") or "").lower(), BrokerOrderStatus.SUBMITTED
            ),
            submitted_quantity=self._num(order.get("quantity")) or proposal.quantity,
            filled_quantity=self._num(order.get("cumulative_quantity")) or 0.0,
            average_fill_price=self._num(order.get("average_price")),
            raw=order,
        )

    # -- protective (OCO) orders --------------------------------------------------

    supports_protective_orders = True

    async def _oco_args(self, bracket: ExitBracket) -> dict[str, Any]:
        return {
            "account_number": await self.account_number(),
            "symbol": bracket.symbol.upper(),
            "side": "sell",
            "quantity": self._decimal(bracket.quantity),
            "time_in_force": "gtc",
            "market_hours": "regular_hours",
            "take_profit_limit_price": self._decimal(
                round(bracket.take_profit_price, 2)
            ),
            "stop_loss_stop_price": self._decimal(round(bracket.stop_loss_price, 2)),
        }

    async def review_protective_order(self, bracket: ExitBracket) -> BrokerReview:
        data = await self._call("review_advanced_order", await self._oco_args(bracket))
        alerts = (
            data.get("order_checks") or data.get("alert") or data.get("alerts") or {}
        )
        listed = alerts if isinstance(alerts, list) else [alerts] if alerts else []
        warnings = [
            str(a.get("alertType") or a) if isinstance(a, dict) else str(a)
            for a in listed
        ]
        return BrokerReview(approved=not warnings, warnings=warnings, raw=data)

    async def place_protective_order(
        self, bracket: ExitBracket, ref_id: str
    ) -> ExecutionReceipt:
        args = await self._oco_args(bracket)
        data = await self._call("place_advanced_order", {**args, "ref_id": ref_id})
        order = (
            data.get("advanced_order")
            if isinstance(data.get("advanced_order"), dict)
            else data
        )
        order_id = order.get("id") or order.get("order_id")
        status = (
            "pending_approval"
            if data.get("customer_approval_required") and not order_id
            else str(order.get("state") or "active")
        )
        return ExecutionReceipt(
            broker_order_id=str(order_id or f"rh_ref_{ref_id}"), status=status, raw=data
        )

    async def cancel_protective_order(self, broker_order_id: str) -> ExecutionReceipt:
        data = await self._call(
            "cancel_advanced_order",
            {
                "account_number": await self.account_number(),
                "order_id": broker_order_id,
            },
        )
        return ExecutionReceipt(
            broker_order_id=broker_order_id,
            status=str(
                data.get("request_status") or data.get("state") or "cancel_requested"
            ),
            raw=data,
        )

    async def get_protective_order(self, broker_order_id: str) -> ProtectiveOrderUpdate:
        if not self._UUID.match(broker_order_id):
            return ProtectiveOrderUpdate(
                ProtectiveOrderStatus.PENDING_APPROVAL,
                raw={"note": "no Robinhood id yet (awaiting approval?)"},
            )
        found = (
            await self._call(
                "get_advanced_orders",
                {
                    "account_number": await self.account_number(),
                    "order_id": broker_order_id,
                },
            )
        ).get("advanced_orders") or []
        group = next(
            (item for item in found if item and item.get("id") == broker_order_id), None
        )
        if group is None:
            return ProtectiveOrderUpdate(
                ProtectiveOrderStatus.PENDING_APPROVAL, raw={"note": "not listed yet"}
            )
        legs = advanced_order_legs(group)
        group_state = str(group.get("state", "")).lower()
        for leg in legs:
            if (
                str(leg.get("state", "")).lower()
                in {"filled", "partially_filled", "partially_filled_rest_cancelled"}
                or (self._num(leg.get("cumulative_quantity")) or 0) > 0
            ):
                stop_leg = (
                    leg.get("trigger") == "stop"
                    or leg.get("stop_price") not in (None, "")
                    or leg.get("type") == "market"
                )
                filled_status = (
                    ProtectiveOrderStatus.STOP_LOSS_FILLED
                    if stop_leg
                    else ProtectiveOrderStatus.TAKE_PROFIT_FILLED
                )
                return ProtectiveOrderUpdate(
                    ProtectiveOrderStatus.PARTIALLY_FILLED
                    if advanced_order_is_open(group)
                    else filled_status,
                    fill_price=self._num(leg.get("average_price")),
                    raw=group,
                )
        if group_state in {"partially_filled", "filled"}:
            return ProtectiveOrderUpdate(
                ProtectiveOrderStatus.PARTIALLY_FILLED, raw=group
            )
        if not advanced_order_is_open(group):
            return ProtectiveOrderUpdate(ProtectiveOrderStatus.CANCELLED, raw=group)
        return ProtectiveOrderUpdate(ProtectiveOrderStatus.ACTIVE, raw=group)

    async def find_protective_order(
        self, since: datetime, ref_ids: set[str]
    ) -> str | None:
        args = {
            "account_number": await self.account_number(),
            "contingency_type": "oco",
            "created_at_gte": since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        for _ in range(20):
            data = await self._call("get_advanced_orders", args)
            for group in data.get("advanced_orders") or []:
                if group and group.get("id") and group.get("ref_id") in ref_ids:
                    return str(group["id"])
            if not data.get("next"):
                break
            args["cursor"] = data["next"]
        return None

    async def trade_approval_state(self, approval_id: str) -> str | None:
        data = await self._call(
            "get_trade_approvals",
            {
                "account_number": await self.account_number(),
                "approval_ids": [approval_id],
            },
        )
        for item in data.get("approvals") or []:
            if item and (item.get("approval_id") or item.get("id")) == approval_id:
                return str(item.get("state") or "").lower() or None
        return None

    # -- approvals ----------------------------------------------------------------

    async def trade_approvals_required(self) -> bool | None:
        data = await self._call(
            "get_trade_approval_setting",
            {"account_number": await self.account_number()},
        )
        setting = data.get("setting") if isinstance(data.get("setting"), dict) else data
        value = setting.get("human_must_approve_trades")
        return value if isinstance(value, bool) else None

    async def list_trade_approvals(self) -> list[TradeApproval]:
        account, cursor, approvals = await self.account_number(), None, []
        for _ in range(20):
            data = await self._call(
                "get_trade_approvals",
                {"account_number": account, **({"cursor": cursor} if cursor else {})},
            )
            for item in data.get("approvals") or []:
                if not isinstance(item, dict) or not (
                    item.get("approval_id") or item.get("id")
                ):
                    continue
                lines = item.get("summary_lines") or []
                approvals.append(
                    TradeApproval(
                        approval_id=str(item.get("approval_id") or item.get("id")),
                        state=str(item.get("state") or "pending").lower(),
                        title=str(item.get("title") or ""),
                        summary_lines=[str(x) for x in lines]
                        if isinstance(lines, list)
                        else [str(lines)],
                        symbol=(
                            str(item["symbol"]).upper() if item.get("symbol") else None
                        ),
                        created_at=self._time(item.get("created_at")),
                        expires_at=self._time(item.get("expires_at")),
                        raw=item,
                    )
                )
            cursor = data.get("next")
            if not cursor:
                break
        return approvals

    async def decline_trade_approval(self, approval_id: str) -> dict[str, Any]:
        return await self._call(
            "decline_trade_approval",
            {"account_number": await self.account_number(), "approval_id": approval_id},
        )

    async def account_orders(self):
        args = {"account_number": await self.account_number()}
        orders = []
        for _ in range(50):
            data = await self._call("get_equity_orders", args.copy())
            page = data.get("orders")
            if not isinstance(page, list) or not all(isinstance(o, dict) for o in page):
                raise MandateRefusal(
                    "mandate.max_total_exposure: malformed broker orders"
                )
            orders.extend(page)
            if not data.get("next"):
                return orders
            args["cursor"] = data["next"]
        raise MandateRefusal("mandate.max_total_exposure: incomplete broker orders")

    # -- order history and realized results ----------------------------------------

    async def list_agent_orders(self, since: datetime) -> list[dict[str, Any]] | None:
        account, cursor, orders = await self.account_number(), None, []
        stamp = since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        for _ in range(50):
            data = await self._call(
                "get_equity_orders",
                {
                    "account_number": account,
                    "agent_initiated": True,
                    "created_at_gte": stamp,
                    **({"cursor": cursor} if cursor else {}),
                },
            )
            orders.extend(o for o in data.get("orders") or [] if isinstance(o, dict))
            cursor = data.get("next")
            if not cursor:
                break
        return orders

    async def realized_pnl(self, start: date, end: date) -> dict[str, Any] | None:
        account = await self._agent_account()
        data = await self._call(
            "get_realized_pnl",
            {
                "account_number": str(
                    account.get("rhs_account_number") or account["account_number"]
                ),
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
                "asset_classes": ["equity"],
            },
        )
        buckets = [b for b in data.get("data_points") or [] if isinstance(b, dict)]
        return {
            "total": self._num(data.get("total_returns")) or 0.0,
            "rate_pct": self._num(data.get("total_rate_of_return")),
            "trade_count": sum(int(b.get("number_of_trades") or 0) for b in buckets),
            "buckets": buckets,
            "raw": {k: v for k, v in data.items() if k != "data_points"},
        }

    async def pnl_trades(self, span: str = "3month") -> list[dict[str, Any]] | None:
        account = await self._agent_account()
        rhs, cursor, trades = (
            str(account.get("rhs_account_number") or account["account_number"]),
            None,
            [],
        )
        for _ in range(50):
            data = await self._call(
                "get_pnl_trade_history",
                {
                    "account_number": rhs,
                    "span": span,
                    "asset_classes": ["equity"],
                    **({"cursor": cursor} if cursor else {}),
                },
            )
            trades.extend(t for t in data.get("trades") or [] if isinstance(t, dict))
            cursor = data.get("next_cursor")
            if not cursor:
                break
        return trades

    # -- helpers ------------------------------------------------------------------

    async def _call(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        raw = await self.transport.call_tool(tool_name, arguments)
        data = raw.get("data", raw) if isinstance(raw, dict) else raw
        data = data if isinstance(data, dict) else {}
        if self.reply_journal is not None:
            self.reply_journal(tool_name, data)
        return data

    async def _equity_order_args(self, proposal: OrderProposal) -> dict[str, Any]:
        if proposal.order_type == OrderType.LIMIT and proposal.limit_price is None:
            raise ValueError("limit orders require limit_price")
        args: dict[str, Any] = {
            "account_number": await self.account_number(),
            "symbol": proposal.symbol.upper(),
            "side": proposal.side.value,
            "type": proposal.order_type.value,
            "quantity": self._decimal(proposal.quantity),
            "time_in_force": "gfd",
            "market_hours": "regular_hours",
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
    def _time(value: Any) -> datetime | None:
        if not value:
            return None
        try:
            return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None

    @staticmethod
    def _normalize_symbols(symbols: list[str]) -> list[str]:
        normalized = [s.strip().upper() for s in symbols if s.strip()]
        if not normalized:
            raise ValueError("at least one symbol is required")
        return normalized
