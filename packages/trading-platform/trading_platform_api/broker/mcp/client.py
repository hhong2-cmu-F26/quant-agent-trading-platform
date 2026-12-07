"""Streamable HTTP pieces for the broker's MCP transport.

Follows the MCP Streamable HTTP transport (protocol 2025-06-18): the client sends
``initialize``, keeps the ``Mcp-Session-Id`` the server returns, confirms with
``notifications/initialized``, then sends every request with the session id and
``MCP-Protocol-Version`` headers. A response may be plain JSON or a
``text/event-stream`` whose events carry the JSON-RPC reply. A 404 on a request that
carried a session id means the session expired, so the client starts a new one.

OAuth here covers the refresh-token grant. The first refresh token comes from a one-time
browser sign-in, ``python -m trading_platform_api.broker.mcp.login``, which writes a credentials
file (JSON: token_url, client_id, scope, resource, refresh_token) that this module reads.

With ``TRADING_PLATFORM_SECRET_STORE=keyring`` the refresh token goes to the OS
keychain (Windows Credential Manager, macOS Keychain, Secret Service) through the
``keyring`` package, and the file keeps only the non-secret fields plus a
``refresh_token_store: keyring`` marker. Reads follow the marker, so a file
written either way keeps working whatever the setting is now.
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

PROTOCOL_VERSION = "2025-06-18"


# Outside the repository on purpose: it holds a long-lived broker credential.
DEFAULT_CREDENTIALS_PATH = (
    Path.home() / ".quant-agent-trading-platform" / "robinhood_mcp.json"
)


class MCPProtocolError(RuntimeError):
    pass


def default_credentials_path() -> Path:
    return Path(
        os.getenv("ROBINHOOD_MCP_REFRESH_TOKEN_PATH") or DEFAULT_CREDENTIALS_PATH
    )


KEYRING_SERVICE = "quant-agent-trading-platform/robinhood-mcp"
KEYRING_MARKER = "refresh_token_store"


def secret_store() -> str:
    store = os.getenv("TRADING_PLATFORM_SECRET_STORE", "file").strip().lower() or "file"
    if store not in {"file", "keyring"}:
        raise ValueError("TRADING_PLATFORM_SECRET_STORE must be 'file' or 'keyring'")
    return store


def _keyring():
    try:
        import keyring
    except ImportError as exc:  # optional dependency
        raise MCPProtocolError(
            "TRADING_PLATFORM_SECRET_STORE=keyring needs the keyring package: "
            "pip install keyring"
        ) from exc
    return keyring


def read_credentials(path: str | Path) -> dict[str, Any]:
    """A credentials file is JSON from ``mcp_login``, or a bare refresh token (older layout).

    A refresh token kept in the OS keychain is read back into the result.
    """
    path = Path(path)
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8").strip()
    if not text.startswith("{"):
        return {"refresh_token": text} if text else {}
    credentials = json.loads(text)
    if credentials.pop(KEYRING_MARKER, None) == "keyring":
        token = _keyring().get_password(KEYRING_SERVICE, str(path.resolve()))
        if not token:
            raise MCPProtocolError(
                f"the refresh token for {path} is missing from the OS keychain; "
                "sign in again with python -m trading_platform_api.broker.mcp.login"
            )
        credentials["refresh_token"] = token
    return credentials


def write_credentials(path: str | Path, credentials: dict[str, Any]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    on_disk = {
        k: v for k, v in credentials.items() if v is not None and k != KEYRING_MARKER
    }
    if secret_store() == "keyring" and on_disk.get("refresh_token"):
        _keyring().set_password(
            KEYRING_SERVICE, str(path.resolve()), on_disk.pop("refresh_token")
        )
        on_disk[KEYRING_MARKER] = "keyring"
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.unlink(missing_ok=True)
    # Created owner-only, so the refresh token is never readable by others, even briefly.
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(on_disk, indent=2))
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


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
            if (
                isinstance(item, dict)
                and item.get("id") == request_id
                and ("result" in item or "error" in item)
            ):
                return item
    return None


@dataclass(frozen=True)
class OAuthClient:
    """The OAuth client that asks the token endpoint for tokens, and for what."""

    token_url: str
    client_id: str
    client_secret: str | None = None
    scope: str | None = None
    resource: str | None = None


class OAuthRefreshTokenProvider:
    """Access tokens from an OAuth refresh-token grant, refreshed shortly before expiry.

    A supplied refresh token takes precedence over the credentials file. Rotated
    tokens are written to the configured path and read on restarts without an override.
    ``clock`` is ``time.time``; tests replace it.
    """

    LEEWAY_SECONDS = 60.0

    def __init__(
        self,
        client: OAuthClient,
        refresh_token: str,
        refresh_token_path: str | Path | None = None,
        http_client: httpx.Client | None = None,
    ):
        self.token_url = client.token_url
        self.client_id = client.client_id
        self.client_secret = client.client_secret
        self.scope = client.scope
        self.resource = client.resource
        self.refresh_token_path = (
            Path(refresh_token_path) if refresh_token_path else None
        )
        self._stored: dict[str, Any] | None = None
        if self.refresh_token_path and self.refresh_token_path.exists():
            is_json = (
                self.refresh_token_path.read_text(encoding="utf-8")
                .lstrip()
                .startswith("{")
            )
            stored = read_credentials(self.refresh_token_path)
            self._stored = stored if is_json else None
            refresh_token = refresh_token or stored.get("refresh_token") or ""
        self.refresh_token = refresh_token
        self._http = http_client or httpx.Client(timeout=30.0)
        self.clock = time.time
        self._leeway = self.LEEWAY_SECONDS
        self._access_token: str | None = None
        self._expires_at = 0.0
        self._lock = threading.Lock()

    def token(self) -> str:
        with self._lock:
            if (
                self._access_token is None
                or self.clock() >= self._expires_at - self._leeway
            ):
                self._refresh()
            return self._access_token  # type: ignore[return-value]

    def invalidate(self) -> None:
        with self._lock:
            self._access_token = None

    def _refresh(self) -> None:
        form = {
            "grant_type": "refresh_token",
            "refresh_token": self.refresh_token,
            "client_id": self.client_id,
        }
        if self.client_secret:
            form["client_secret"] = self.client_secret
        if self.scope:
            form["scope"] = self.scope
        if self.resource:
            form["resource"] = self.resource
        response = self._http.post(
            self.token_url, data=form, headers={"accept": "application/json"}
        )
        if response.status_code != 200:
            raise MCPProtocolError(
                f"OAuth token refresh failed with HTTP {response.status_code}; the sign-in may "
                "have expired: run python -m trading_platform_api.broker.mcp.login"
            )
        body = response.json()
        if not body.get("access_token"):
            raise MCPProtocolError("OAuth token response has no access_token")
        self._access_token = body["access_token"]
        self._expires_at = self.clock() + float(body.get("expires_in", 3600))
        rotated = body.get("refresh_token")
        if rotated and rotated != self.refresh_token:
            self.refresh_token = rotated
            if self.refresh_token_path and self._stored is not None:
                self._stored["refresh_token"] = rotated
                write_credentials(self.refresh_token_path, self._stored)
            elif self.refresh_token_path:
                self.refresh_token_path.parent.mkdir(parents=True, exist_ok=True)
                self.refresh_token_path.write_text(rotated, encoding="utf-8")
