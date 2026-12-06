"""Streamable HTTP pieces for the broker's MCP transport.

Follows the MCP Streamable HTTP transport (protocol 2025-06-18): the client sends
``initialize``, keeps the ``Mcp-Session-Id`` the server returns, confirms with
``notifications/initialized``, then sends every request with the session id and
``MCP-Protocol-Version`` headers. A response may be plain JSON or a
``text/event-stream`` whose events carry the JSON-RPC reply. A 404 on a request that
carried a session id means the session expired, so the client starts a new one.

OAuth here covers only the refresh-token grant: obtaining the first refresh token
(authorization code with PKCE, in a browser) is a one-time manual step.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import httpx

PROTOCOL_VERSION = "2025-06-18"


class MCPProtocolError(RuntimeError):
    pass


def parse_sse_messages(body: str) -> list[Any]:
    """JSON payloads of the ``data:`` fields of each server-sent event in ``body``."""
    messages, data = [], []
    for line in body.replace("\r\n", "\n").split("\n") + [""]:
        if line == "":
            if data:
                payload = "\n".join(data)
                data = []
                try:
                    messages.append(json.loads(payload))
                except json.JSONDecodeError:
                    continue
        elif line.startswith("data:"):
            data.append(line[5:].lstrip(" ") if line[5:6] == " " else line[5:])
    return messages


def find_response(messages: list[Any], request_id: Any) -> dict[str, Any] | None:
    for message in messages:
        batch = message if isinstance(message, list) else [message]
        for item in batch:
            if isinstance(item, dict) and item.get("id") == request_id and ("result" in item or "error" in item):
                return item
    return None


class OAuthRefreshTokenProvider:
    """Access tokens from an OAuth refresh-token grant, refreshed shortly before expiry.

    A rotated refresh token is written to ``refresh_token_path`` (if given) so a restart
    does not fall back to a token the server has already retired.
    """

    def __init__(self, token_url: str, client_id: str, refresh_token: str, client_secret: str | None = None,
                 scope: str | None = None, refresh_token_path: str | Path | None = None,
                 http_client: httpx.Client | None = None, clock=time.time, leeway_seconds: float = 60.0):
        self.token_url = token_url
        self.client_id = client_id
        self.client_secret = client_secret
        self.scope = scope
        self.refresh_token_path = Path(refresh_token_path) if refresh_token_path else None
        if self.refresh_token_path and self.refresh_token_path.exists():
            refresh_token = self.refresh_token_path.read_text(encoding="utf-8").strip() or refresh_token
        self.refresh_token = refresh_token
        self._http = http_client or httpx.Client(timeout=30.0)
        self._clock = clock
        self._leeway = leeway_seconds
        self._access_token: str | None = None
        self._expires_at = 0.0
        self._lock = threading.Lock()

    def token(self) -> str:
        with self._lock:
            if self._access_token is None or self._clock() >= self._expires_at - self._leeway:
                self._refresh()
            return self._access_token  # type: ignore[return-value]

    def invalidate(self) -> None:
        with self._lock:
            self._access_token = None

    def _refresh(self) -> None:
        form = {"grant_type": "refresh_token", "refresh_token": self.refresh_token, "client_id": self.client_id}
        if self.client_secret:
            form["client_secret"] = self.client_secret
        if self.scope:
            form["scope"] = self.scope
        response = self._http.post(self.token_url, data=form, headers={"accept": "application/json"})
        if response.status_code != 200:
            raise MCPProtocolError(f"OAuth token refresh failed with HTTP {response.status_code}")
        body = response.json()
        if not body.get("access_token"):
            raise MCPProtocolError("OAuth token response has no access_token")
        self._access_token = body["access_token"]
        self._expires_at = self._clock() + float(body.get("expires_in", 3600))
        rotated = body.get("refresh_token")
        if rotated and rotated != self.refresh_token:
            self.refresh_token = rotated
            if self.refresh_token_path:
                self.refresh_token_path.parent.mkdir(parents=True, exist_ok=True)
                self.refresh_token_path.write_text(rotated, encoding="utf-8")
