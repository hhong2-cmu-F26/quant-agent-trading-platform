"""The refresh token through the real OS keychain, not a stand-in.

Run with ``pytest -m integration packages/trading-platform/tests/test_keyring_integration.py``
after ``pip install keyring``. It writes one throwaway entry under the platform's
keychain service and deletes it afterwards.
"""

from __future__ import annotations

import json

import pytest

from trading_platform_api.broker.mcp import client as mcp_client

keyring = pytest.importorskip("keyring")
pytestmark = pytest.mark.integration


def test_refresh_token_round_trips_through_the_os_keychain(tmp_path, monkeypatch):
    from keyring.backends import fail

    if isinstance(keyring.get_keyring(), fail.Keyring):
        pytest.skip("no OS keychain backend on this machine")
    monkeypatch.setenv("TRADING_PLATFORM_SECRET_STORE", "keyring")
    path = tmp_path / "robinhood_mcp.json"
    username = str(path.resolve())
    token = "throwaway-refresh-token-for-the-keychain-test"
    try:
        mcp_client.write_credentials(
            path, {"refresh_token": token, "client_id": "test-client"}
        )
        on_disk = json.loads(path.read_text(encoding="utf-8"))
        assert "refresh_token" not in on_disk
        assert on_disk[mcp_client.KEYRING_MARKER] == "keyring"
        assert keyring.get_password(mcp_client.KEYRING_SERVICE, username) == token

        assert mcp_client.read_credentials(path) == {
            "refresh_token": token,
            "client_id": "test-client",
        }

        # a rotated token replaces the stored one
        mcp_client.write_credentials(
            path, {"refresh_token": token + "-2", "client_id": "test-client"}
        )
        assert mcp_client.read_credentials(path)["refresh_token"] == token + "-2"

        keyring.delete_password(mcp_client.KEYRING_SERVICE, username)
        with pytest.raises(
            mcp_client.MCPProtocolError, match="missing from the OS keychain"
        ):
            mcp_client.read_credentials(path)
    finally:
        try:
            keyring.delete_password(mcp_client.KEYRING_SERVICE, username)
        except keyring.errors.PasswordDeleteError:
            pass
