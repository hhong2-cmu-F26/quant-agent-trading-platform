import asyncio
import base64
import hashlib
import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from trading_platform_api.broker.mcp import client as mcp_client
from trading_platform_api.broker.mcp import login as mcp_login
from trading_platform_api.broker.gateway import HTTPMCPTransport, MCPAuthError
from trading_platform_api.broker.factory import build_broker_gateway_from_env
from trading_platform_api.broker.mcp.client import (
    MCPProtocolError,
    OAuthClient,
    OAuthRefreshTokenProvider,
)

ENDPOINT = "https://broker.test/mcp/trading"


class FakeAuth:
    """The MCP server and its authorization server, shaped like Robinhood's published metadata."""

    def __init__(self):
        self.registered, self.token_forms = [], []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == ENDPOINT:
            return httpx.Response(
                401,
                headers={
                    "www-authenticate": "Bearer resource_metadata="
                    '"https://broker.test/.well-known/oauth-protected-resource/mcp/trading"'
                },
            )
        if url.endswith("/.well-known/oauth-protected-resource/mcp/trading"):
            return httpx.Response(
                200,
                json={
                    "authorization_servers": [ENDPOINT],
                    "resource": ENDPOINT,
                    "scopes_supported": ["internal"],
                },
            )
        if (
            url
            == "https://broker.test/.well-known/oauth-authorization-server/mcp/trading"
        ):
            return httpx.Response(
                200,
                json={
                    "issuer": ENDPOINT,
                    "authorization_endpoint": "https://login.test/oauth",
                    "token_endpoint": "https://api.test/oauth2/token/",
                    "registration_endpoint": "https://broker.test/oauth/trading/register",
                    "code_challenge_methods_supported": ["S256"],
                },
            )
        if url.endswith("/register"):
            self.registered.append(json.loads(request.content))
            return httpx.Response(201, json={"client_id": "cid-1"})
        if url == "https://api.test/oauth2/token/":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.token_forms.append(form)
            return httpx.Response(
                200,
                json={"access_token": "at", "refresh_token": "rt", "expires_in": 600},
            )
        return httpx.Response(404)


class FakeListener:
    redirect_uri = "http://127.0.0.1:5555/callback"

    def __init__(self, reply=None):
        self.url, self.reply, self.closed = None, reply, False

    def wait(self, timeout):
        query = {k: v[0] for k, v in parse_qs(urlsplit(self.url).query).items()}
        self.query = query
        return (
            self.reply(query)
            if self.reply
            else {"code": "c0de", "state": query["state"], "iss": ENDPOINT}
        )

    def close(self):
        self.closed = True


def run_login(tmp_path, reply=None):
    auth, listener = FakeAuth(), FakeListener(reply)

    def out(text):
        if "https://login.test/oauth" in text:
            listener.url = text.split()[-1]

    result = mcp_login.login(
        ENDPOINT,
        tmp_path / "creds.json",
        mcp_login.LoginSettings(
            open_browser=False,
            http=httpx.Client(transport=httpx.MockTransport(auth)),
            listener=listener,
            out=out,
        ),
    )
    return auth, listener, result


def test_login_discovers_registers_and_saves_the_refresh_token(tmp_path):
    auth, listener, _ = run_login(tmp_path)
    assert auth.registered[0]["redirect_uris"] == [listener.redirect_uri]
    assert auth.registered[0]["token_endpoint_auth_method"] == "none"
    q = listener.query
    assert q["client_id"] == "cid-1" and q["code_challenge_method"] == "S256"
    assert q["resource"] == ENDPOINT and q["scope"] == "internal"
    form = auth.token_forms[0]
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(form["code_verifier"].encode()).digest()
    ).rstrip(b"=")
    assert challenge.decode() == q["code_challenge"]
    assert (
        form["grant_type"] == "authorization_code"
        and form["code"] == "c0de"
        and form["resource"] == ENDPOINT
    )
    saved = json.loads((tmp_path / "creds.json").read_text())
    assert saved == {
        "endpoint": ENDPOINT,
        "token_url": "https://api.test/oauth2/token/",
        "client_id": "cid-1",
        "scope": "internal",
        "resource": ENDPOINT,
        "refresh_token": "rt",
    }
    assert listener.closed


@pytest.mark.parametrize(
    "reply, message",
    [
        (lambda q: {"code": "x", "state": "forged"}, "wrong state"),
        (
            lambda q: {"code": "x", "state": q["state"], "iss": "https://evil.test"},
            "issuer",
        ),
        (lambda q: {"error": "access_denied", "state": q["state"]}, "access_denied"),
        (lambda q: None, "timed out"),
    ],
)
def test_login_rejects_a_bad_callback(tmp_path, reply, message):
    with pytest.raises(MCPProtocolError, match=message):
        run_login(tmp_path, reply)
    assert not (tmp_path / "creds.json").exists()


def test_factory_uses_the_saved_sign_in(monkeypatch, tmp_path):
    run_login(tmp_path)
    monkeypatch.setattr(mcp_client, "DEFAULT_CREDENTIALS_PATH", tmp_path / "creds.json")
    monkeypatch.setenv("TRADING_PLATFORM_BROKER_GATEWAY", "robinhood_mcp")
    provider = build_broker_gateway_from_env().transport.token_provider
    assert isinstance(provider, OAuthRefreshTokenProvider)
    assert (
        provider.token_url,
        provider.client_id,
        provider.refresh_token,
        provider.resource,
    ) == ("https://api.test/oauth2/token/", "cid-1", "rt", ENDPOINT)


@pytest.mark.parametrize("custom_path", [False, True])
def test_explicit_refresh_token_overrides_saved_sign_in(
    monkeypatch, tmp_path, custom_path
):
    run_login(tmp_path)
    path = tmp_path / "creds.json"
    if custom_path:
        monkeypatch.setenv("ROBINHOOD_MCP_REFRESH_TOKEN_PATH", str(path))
    else:
        monkeypatch.setattr(mcp_client, "DEFAULT_CREDENTIALS_PATH", path)
    monkeypatch.setenv("TRADING_PLATFORM_BROKER_GATEWAY", "robinhood_mcp")
    monkeypatch.setenv("ROBINHOOD_MCP_REFRESH_TOKEN", "replacement")
    provider = build_broker_gateway_from_env().transport.token_provider
    auth = FakeAuth()
    provider._http = httpx.Client(transport=httpx.MockTransport(auth))

    assert provider.token() == "at"
    assert auth.token_forms[0]["refresh_token"] == "replacement"
    monkeypatch.delenv("ROBINHOOD_MCP_REFRESH_TOKEN")
    restarted = build_broker_gateway_from_env().transport.token_provider
    assert restarted.refresh_token == "rt"


@pytest.mark.parametrize("legacy_file", [False, True])
def test_rotated_refresh_token_survives_restart(tmp_path, legacy_file):
    path = tmp_path / "creds.json"
    credentials = {
        "token_url": "https://api.test/t",
        "client_id": "cid",
        "resource": ENDPOINT,
        "refresh_token": "rt0",
    }
    if legacy_file:
        path.write_text("rt0", encoding="utf-8")
    else:
        mcp_client.write_credentials(path, credentials)
    forms = []

    def token_endpoint(request):
        forms.append(parse_qs(request.content.decode()))
        return httpx.Response(200, json={"access_token": "at1", "refresh_token": "rt1"})

    provider = OAuthRefreshTokenProvider(
        OAuthClient("https://api.test/t", "cid", resource=ENDPOINT),
        "",
        refresh_token_path=path,
        http_client=httpx.Client(transport=httpx.MockTransport(token_endpoint)),
    )
    assert provider.token() == "at1"
    assert forms[0]["refresh_token"] == ["rt0"] and forms[0]["resource"] == [ENDPOINT]
    if legacy_file:
        assert path.read_text(encoding="utf-8") == "rt1"
    else:
        assert json.loads(path.read_text(encoding="utf-8")) == {
            **credentials,
            "refresh_token": "rt1",
        }
    restarted = OAuthRefreshTokenProvider(
        OAuthClient("https://api.test/t", "cid"), "", refresh_token_path=path
    )
    assert restarted.refresh_token == "rt1"


def test_401_without_a_token_points_to_the_sign_in():
    client = HTTPMCPTransport(
        ENDPOINT, http_client=httpx.Client(transport=httpx.MockTransport(FakeAuth()))
    )
    with pytest.raises(
        MCPAuthError, match="no access token is configured.*broker.mcp.login"
    ):
        asyncio.run(client.list_tools())


def test_real_callback_listener_captures_the_redirect():
    listener = mcp_login.CallbackListener()
    try:
        response = httpx.get(listener.redirect_uri + "?code=abc&state=s1")
        assert response.status_code == 200 and "Signed in" in response.text
        assert listener.wait(5) == {"code": "abc", "state": "s1"}
    finally:
        listener.close()
