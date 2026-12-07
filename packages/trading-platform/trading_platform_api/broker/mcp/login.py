"""Sign in to a broker MCP server once and keep the refresh token.

    python -m trading_platform_api.broker.mcp.login [--no-browser] [--path FILE] [--no-check]

Follows MCP authorization (protocol 2025-06-18):

1. Discovery: the server's 401 names its protected-resource metadata, which names the
   authorization server, whose metadata gives the authorize, token and registration URLs.
2. Dynamic client registration (RFC 7591) as a public client whose redirect URI is a
   one-shot listener on 127.0.0.1.
3. Authorization code with PKCE (S256). The person signs in on the broker's own page in
   their own browser; this command never sees a password.
4. The code is exchanged for tokens, and the refresh token, client id and token URL are
   written to a credentials file that the API and worker read (see ``broker_factory``).

Afterwards it lists the server's tools and compares them with the adapter's, as
``mcp_check`` does. It never calls a tool.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.server
import json
import os
import re
import secrets
import sys
import threading
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from .client import (
    PROTOCOL_VERSION,
    MCPProtocolError,
    default_credentials_path,
    write_credentials,
)

CLIENT_NAME = "quant-agent-trading-platform"


@dataclass
class AuthServer:
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str | None
    scopes: list[str]
    resource: str


def _well_known(url: str, name: str) -> list[str]:
    """RFC 8414 path-inserted form first, then the path-appended form some servers use."""
    parts = urlsplit(url)
    origin, path = f"{parts.scheme}://{parts.netloc}", parts.path.rstrip("/")
    candidates = [f"{origin}/.well-known/{name}{path}"]
    if path:
        candidates.append(f"{origin}{path}/.well-known/{name}")
    else:
        candidates.append(f"{origin}/.well-known/{name}")
    return list(dict.fromkeys(candidates))


def _get_json(http: httpx.Client, urls: list[str]) -> dict[str, Any] | None:
    for url in urls:
        try:
            response = http.get(url, headers={"accept": "application/json"})
        except httpx.HTTPError:
            continue
        if response.status_code == 200:
            try:
                return response.json()
            except ValueError:
                continue
    return None


def discover(endpoint: str, http: httpx.Client) -> AuthServer:
    probe = http.post(
        endpoint,
        headers={
            "accept": "application/json, text/event-stream",
            "content-type": "application/json",
        },
        content=json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 0,
                "method": "initialize",
                "params": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": CLIENT_NAME, "version": "0.1.0"},
                },
            }
        ),
    )
    if probe.status_code != 401:
        raise MCPProtocolError(
            f"expected the server to ask for authorization (401), got HTTP {probe.status_code}"
        )
    match = re.search(
        r'resource_metadata="([^"]+)"', probe.headers.get("www-authenticate", "")
    )
    prm_urls = (
        [match.group(1)] if match else _well_known(endpoint, "oauth-protected-resource")
    )
    prm = _get_json(http, prm_urls)
    if not prm or not prm.get("authorization_servers"):
        raise MCPProtocolError(
            "the server published no protected-resource metadata naming an authorization server"
        )
    issuer = prm["authorization_servers"][0]
    meta = _get_json(
        http,
        _well_known(issuer, "oauth-authorization-server")
        + _well_known(issuer, "openid-configuration"),
    )
    if (
        not meta
        or not meta.get("authorization_endpoint")
        or not meta.get("token_endpoint")
    ):
        raise MCPProtocolError(f"no authorization server metadata found for {issuer}")
    if "S256" not in meta.get("code_challenge_methods_supported", ["S256"]):
        raise MCPProtocolError("the authorization server does not support PKCE S256")
    return AuthServer(
        issuer=meta.get("issuer", issuer),
        authorization_endpoint=meta["authorization_endpoint"],
        token_endpoint=meta["token_endpoint"],
        registration_endpoint=meta.get("registration_endpoint"),
        scopes=list(prm.get("scopes_supported") or meta.get("scopes_supported") or []),
        resource=prm.get("resource") or endpoint,
    )


def register_client(server: AuthServer, redirect_uri: str, http: httpx.Client) -> str:
    if not server.registration_endpoint:
        raise MCPProtocolError(
            "the authorization server offers no dynamic client registration; "
            "set ROBINHOOD_MCP_CLIENT_ID to a client id issued to you"
        )
    response = http.post(
        server.registration_endpoint,
        json={
            "client_name": CLIENT_NAME,
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            **({"scope": " ".join(server.scopes)} if server.scopes else {}),
        },
    )
    if response.status_code not in (200, 201):
        raise MCPProtocolError(
            f"client registration failed with HTTP {response.status_code}: {response.text[:300]}"
        )
    client_id = response.json().get("client_id")
    if not client_id:
        raise MCPProtocolError("client registration returned no client_id")
    return client_id


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    return verifier, challenge


@dataclass(frozen=True)
class SignIn:
    """One browser sign-in: the client, where the browser comes back, and the PKCE
    verifier/challenge and state that tie the reply to this attempt."""

    client_id: str
    redirect_uri: str
    verifier: str
    challenge: str
    state: str


def authorize_url(server: AuthServer, sign_in: SignIn) -> str:
    query = {
        "response_type": "code",
        "client_id": sign_in.client_id,
        "redirect_uri": sign_in.redirect_uri,
        "code_challenge": sign_in.challenge,
        "code_challenge_method": "S256",
        "state": sign_in.state,
        "resource": server.resource,
    }
    if server.scopes:
        query["scope"] = " ".join(server.scopes)
    sep = "&" if "?" in server.authorization_endpoint else "?"
    return server.authorization_endpoint + sep + urlencode(query)


class CallbackListener:
    """A one-shot HTTP listener on 127.0.0.1 that captures the redirect's query."""

    def __init__(self, port: int = 0):
        listener = self
        self.params: dict[str, str] | None = None
        self._done = threading.Event()

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                parts = urlsplit(self.path)
                if parts.path != "/callback":
                    self.send_response(404)
                    self.end_headers()
                    return
                listener.params = {k: v[0] for k, v in parse_qs(parts.query).items()}
                ok = "code" in listener.params
                self.send_response(200)
                self.send_header("content-type", "text/html; charset=utf-8")
                self.end_headers()
                message = (
                    "Signed in. You can close this tab and return to the terminal."
                    if ok
                    else "Sign-in did not complete. Return to the terminal for details."
                )
                self.wfile.write(
                    f"<!doctype html><title>Sign-in</title><p>{message}</p>".encode()
                )
                listener._done.set()

            def log_message(self, *args):
                pass

        self._server = http.server.HTTPServer(("127.0.0.1", port), Handler)
        self.redirect_uri = (
            f"http://127.0.0.1:{self._server.server_address[1]}/callback"
        )
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def wait(self, timeout: float) -> dict[str, str] | None:
        self._done.wait(timeout)
        return self.params

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def check_callback(params: dict[str, str] | None, state: str, issuer: str) -> str:
    if params is None:
        raise MCPProtocolError(
            "timed out waiting for the browser to return from sign-in"
        )
    if params.get("error"):
        raise MCPProtocolError(
            f"sign-in failed: {params['error']} {params.get('error_description', '')}".strip()
        )
    if not secrets.compare_digest(params.get("state", ""), state):
        raise MCPProtocolError(
            "the sign-in response carried the wrong state; it was not started here"
        )
    if params.get("iss") and params["iss"].rstrip("/") != issuer.rstrip("/"):
        raise MCPProtocolError(
            f"the sign-in response came from issuer {params['iss']}, expected {issuer}"
        )
    if not params.get("code"):
        raise MCPProtocolError("the sign-in response carried no authorization code")
    return params["code"]


def exchange_code(
    server: AuthServer, sign_in: SignIn, code: str, http: httpx.Client
) -> dict[str, Any]:
    response = http.post(
        server.token_endpoint,
        headers={"accept": "application/json"},
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": sign_in.redirect_uri,
            "client_id": sign_in.client_id,
            "code_verifier": sign_in.verifier,
            "resource": server.resource,
        },
    )
    if response.status_code != 200:
        raise MCPProtocolError(
            f"token exchange failed with HTTP {response.status_code}: {response.text[:300]}"
        )
    body = response.json()
    if not body.get("access_token"):
        raise MCPProtocolError("the token response has no access_token")
    if not body.get("refresh_token"):
        raise MCPProtocolError(
            "the token response has no refresh_token, so the sign-in could not be kept"
        )
    return body


@dataclass
class LoginSettings:
    """How ``login`` runs: whether it opens the browser, how long it waits, a client
    id to reuse instead of registering one, and (for tests) the HTTP client,
    callback listener and output."""

    open_browser: bool = True
    timeout: float = 300.0
    client_id: str | None = None
    http: httpx.Client | None = None
    listener: CallbackListener | None = None
    out: Any = print


def login(
    endpoint: str, path: Path, settings: LoginSettings | None = None
) -> dict[str, Any]:
    settings = settings or LoginSettings()
    out = settings.out
    http = settings.http or httpx.Client(timeout=30.0, follow_redirects=False)
    server = discover(endpoint, http)
    listener = settings.listener or CallbackListener()
    try:
        client_id = settings.client_id or register_client(
            server, listener.redirect_uri, http
        )
        verifier, challenge = pkce_pair()
        sign_in = SignIn(
            client_id,
            listener.redirect_uri,
            verifier,
            challenge,
            secrets.token_urlsafe(24),
        )
        url = authorize_url(server, sign_in)
        out(
            "Sign in to the broker in your browser. If it did not open, visit:\n  "
            + url
        )
        if settings.open_browser:
            webbrowser.open(url)
        code = check_callback(
            listener.wait(settings.timeout), sign_in.state, server.issuer
        )
    finally:
        listener.close()
    tokens = exchange_code(server, sign_in, code, http)
    credentials = {
        "endpoint": endpoint,
        "token_url": server.token_endpoint,
        "client_id": client_id,
        "scope": " ".join(server.scopes) or None,
        "resource": server.resource,
        "refresh_token": tokens["refresh_token"],
    }
    write_credentials(path, credentials)
    out(f"Saved the refresh token to {path}")
    return {**credentials, "access_token": tokens["access_token"]}


def main(argv: list[str] | None = None) -> int:
    from ..gateway import RobinhoodMCPGateway

    parser = argparse.ArgumentParser(
        prog="python -m trading_platform_api.broker.mcp.login",
        description=__doc__.split("\n")[0],
    )
    parser.add_argument(
        "--endpoint",
        default=os.getenv("ROBINHOOD_MCP_ENDPOINT", RobinhoodMCPGateway.MCP_ENDPOINT),
    )
    parser.add_argument(
        "--path",
        type=Path,
        default=None,
        help="credentials file (default: %(default)s)",
    )
    parser.add_argument("--client-id", default=os.getenv("ROBINHOOD_MCP_CLIENT_ID"))
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="print the sign-in URL without opening it",
    )
    parser.add_argument(
        "--no-check",
        action="store_true",
        help="skip listing the server's tools afterwards",
    )
    parser.add_argument(
        "--timeout", type=float, default=300.0, help="seconds to wait for the sign-in"
    )
    args = parser.parse_args(argv)
    path = args.path or default_credentials_path()
    try:
        login(
            args.endpoint,
            path,
            LoginSettings(
                open_browser=not args.no_browser,
                timeout=args.timeout,
                client_id=args.client_id,
            ),
        )
    except (MCPProtocolError, httpx.HTTPError) as exc:
        print(f"Sign-in failed: {exc}", file=sys.stderr)
        return 2
    if args.no_check:
        return 0
    from . import check as mcp_check

    os.environ["TRADING_PLATFORM_BROKER_GATEWAY"] = "robinhood_mcp"
    os.environ["ROBINHOOD_MCP_ENDPOINT"] = args.endpoint
    os.environ["ROBINHOOD_MCP_REFRESH_TOKEN_PATH"] = str(path)
    return mcp_check.main()


if __name__ == "__main__":
    sys.exit(main())
