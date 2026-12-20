import asyncio
import json

import httpx
import pytest

from trading_platform_api.broker.gateway import HTTPMCPTransport, MCPTransportError
from trading_platform_api.broker.mcp.client import (
    OAuthClient,
    OAuthRefreshTokenProvider,
    parse_sse_messages,
)


class FakeServer:
    """A Streamable HTTP MCP server double that records what the client sent."""

    def __init__(self, sse=False, expire_after=None, require_token=None):
        self.sse = sse
        self.expire_after = expire_after
        self.require_token = require_token
        self.requests = []
        self.sessions = 0
        self.tool_calls = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.requests.append((request.method, dict(request.headers), body))
        if (
            self.require_token
            and request.headers.get("authorization") != f"Bearer {self.require_token}"
        ):
            return httpx.Response(401)
        method = body.get("method")
        if method == "initialize":
            self.sessions += 1
            return self._reply(
                body["id"],
                {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "fake"},
                },
                headers={"mcp-session-id": f"s{self.sessions}"},
            )
        assert request.headers.get("mcp-session-id") == f"s{self.sessions}"
        assert request.headers.get("mcp-protocol-version") == "2025-06-18"
        if method == "notifications/initialized":
            return httpx.Response(202)
        if (
            self.expire_after is not None
            and self.tool_calls >= self.expire_after
            and self.sessions == 1
        ):
            return httpx.Response(404)
        self.tool_calls += 1
        if method == "tools/list":
            return self._reply(body["id"], {"tools": [{"name": "get_equity_quotes"}]})
        return self._reply(
            body["id"], {"structuredContent": {"echo": body["params"]["arguments"]}}
        )

    def _reply(self, request_id, result, headers=None):
        message = {"jsonrpc": "2.0", "id": request_id, "result": result}
        if self.sse:
            text = (
                ': keepalive\n\nevent: message\ndata: {"jsonrpc":"2.0","method":"notifications/progress"}\n\n'
                f"event: message\ndata: {json.dumps(message)}\n\n"
            )
            return httpx.Response(
                200,
                text=text,
                headers={"content-type": "text/event-stream", **(headers or {})},
            )
        return httpx.Response(200, json=message, headers=headers or {})


def transport(server, **kw):
    return HTTPMCPTransport(
        "https://mcp.test/mcp",
        http_client=httpx.Client(transport=httpx.MockTransport(server)),
        **kw,
    )


@pytest.mark.parametrize("sse", [False, True])
def test_handshake_then_tool_call_with_session_headers(sse):
    server = FakeServer(sse=sse)
    client = transport(server, auth="tok")
    assert asyncio.run(
        client.call_tool("get_equity_quotes", {"symbols": ["AAPL"]})
    ) == {"echo": {"symbols": ["AAPL"]}}
    methods = [body["method"] for _, _, body in server.requests]
    assert methods == ["initialize", "notifications/initialized", "tools/call"]
    init_headers = server.requests[0][1]
    assert (
        "text/event-stream" in init_headers["accept"]
        and init_headers["authorization"] == "Bearer tok"
    )
    assert "mcp-session-id" not in init_headers
    assert client.session_id == "s1" and client.server_info == {"name": "fake"}
    asyncio.run(client.call_tool("x", {}))
    assert [b["method"] for _, _, b in server.requests].count("initialize") == 1
    assert [t["name"] for t in asyncio.run(client.list_tools())] == [
        "get_equity_quotes"
    ]


def test_expired_session_is_renewed_once():
    server = FakeServer(expire_after=1)
    client = transport(server)
    asyncio.run(client.call_tool("a", {}))
    assert asyncio.run(client.call_tool("b", {"n": 1})) == {"echo": {"n": 1}}
    assert server.sessions == 2 and client.session_id == "s2"


def test_tool_error_result_raises():
    def server(request):
        body = json.loads(request.content)
        if body["method"] == "initialize":
            return httpx.Response(
                200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}}
            )
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": "market closed"}],
                },
            },
        )

    with pytest.raises(MCPTransportError, match="market closed"):
        asyncio.run(transport(server).call_tool("place_equity_order", {}))


def test_oauth_refresh_rotates_and_retries_on_401(tmp_path):
    issued = []

    def token_endpoint(request):
        form = dict(x.split("=") for x in request.content.decode().split("&"))
        assert form["grant_type"] == "refresh_token"
        issued.append(form["refresh_token"])
        n = len(issued)
        return httpx.Response(
            200,
            json={
                "access_token": f"at{n}",
                "expires_in": 3600,
                "refresh_token": f"rt{n}",
            },
        )

    path = tmp_path / "refresh_token"
    now = {"t": 0.0}
    provider = OAuthRefreshTokenProvider(
        OAuthClient("https://auth.test/token", "client"),
        "rt0",
        refresh_token_path=path,
        http_client=httpx.Client(transport=httpx.MockTransport(token_endpoint)),
    )
    provider.clock = lambda: now["t"]
    assert provider.token() == "at1" and provider.token() == "at1"
    assert path.read_text() == "rt1"
    now["t"] = 3590  # inside the refresh leeway
    assert provider.token() == "at2" and issued == ["rt0", "rt1"]

    server = FakeServer(require_token="at3")
    client = transport(server, auth=provider)
    assert asyncio.run(client.call_tool("a", {})) == {"echo": {}}
    assert issued == ["rt0", "rt1", "rt2"]


def test_sse_parser_joins_multiline_data_and_skips_comments():
    body = ': ping\n\ndata: {"a":\ndata: 1}\n\ndata: not json\n\n'
    assert parse_sse_messages(body) == [{"a": 1}]


def test_factory_builds_oauth_provider(monkeypatch, tmp_path):
    from trading_platform_api.broker.factory import build_broker_gateway_from_env

    monkeypatch.setenv("TRADING_PLATFORM_BROKER_GATEWAY", "robinhood_mcp")
    monkeypatch.setenv("ROBINHOOD_MCP_REFRESH_TOKEN", "rt")
    monkeypatch.delenv("ROBINHOOD_MCP_OAUTH_TOKEN_URL", raising=False)
    with pytest.raises(ValueError, match="TOKEN_URL"):
        build_broker_gateway_from_env()
    monkeypatch.setenv("ROBINHOOD_MCP_OAUTH_TOKEN_URL", "https://auth.test/token")
    monkeypatch.setenv("ROBINHOOD_MCP_CLIENT_ID", "cid")
    gateway = build_broker_gateway_from_env()
    assert isinstance(gateway.transport.token_provider, OAuthRefreshTokenProvider)


def test_mcp_check_reports_missing_tools():
    from trading_platform_api.broker.mcp.check import compare

    missing, extra = compare(["get_accounts", "get_portfolio", "search"])
    assert (
        "place_equity_order" in missing
        and "get_accounts" not in missing
        and extra == ["search"]
    )


def test_halt_during_refresh_prevents_equity_retry(tmp_path, permit_equity):
    from trading_platform_api.broker.gateway import RobinhoodMCPGateway
    from trading_platform_api.broker.halt import HaltGuard, TradingHalted
    from trading_platform_api.core.sqlite_store import SQLiteStore

    class Provider:
        def token(self):
            return "token"

        def invalidate(self):
            (tmp_path / "HALT").touch()

    server = FakeServer()
    client = transport(server, auth=Provider())
    gateway = RobinhoodMCPGateway(client)
    gateway.halt_guard = HaltGuard(SQLiteStore(tmp_path / "state.db"))
    client.call_tool_sync("get_equity_quotes", {})
    server.require_token = "expired"
    with permit_equity(gateway), pytest.raises(TradingHalted):
        client.call_tool_sync("place_equity_order", {})
    assert (
        len(
            [
                r
                for r in server.requests
                if r[2].get("params", {}).get("name") == "place_equity_order"
            ]
        )
        == 1
    )


def test_consent_expires_during_http_retry(permit_equity, monkeypatch):
    from datetime import UTC, datetime
    from trading_platform_api.broker.gateway import RobinhoodMCPGateway
    from trading_platform_api.trading import mandate

    class Provider:
        def token(self):
            return "token"

        def invalidate(self):
            monkeypatch.setattr(
                mandate, "utc_now", lambda: datetime(2100, 1, 1, tzinfo=UTC)
            )

    server = FakeServer()
    client = transport(server, auth=Provider())
    gateway = RobinhoodMCPGateway(client)
    client.call_tool_sync("get_equity_quotes", {})
    server.require_token = "expired"
    with (
        permit_equity(gateway),
        pytest.raises(mandate.MandateRefusal, match="consent.expires_at"),
    ):
        client.call_tool_sync("place_equity_order", {})
    assert (
        sum(
            r[2].get("params", {}).get("name") == "place_equity_order"
            for r in server.requests
        )
        == 1
    )
