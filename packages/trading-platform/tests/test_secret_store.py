import json
import sys
import types

import httpx
import pytest

from trading_platform_api.broker.mcp.client import (
    KEYRING_SERVICE,
    MCPProtocolError,
    OAuthClient,
    OAuthRefreshTokenProvider,
    read_credentials,
    write_credentials,
)


@pytest.fixture
def fake_keyring(monkeypatch):
    vault = {}
    module = types.SimpleNamespace(
        set_password=lambda service, user, secret: vault.__setitem__(
            (service, user), secret
        ),
        get_password=lambda service, user: vault.get((service, user)),
    )
    monkeypatch.setitem(sys.modules, "keyring", module)
    monkeypatch.setenv("TRADING_PLATFORM_SECRET_STORE", "keyring")
    return vault


def test_keyring_mode_keeps_the_token_out_of_the_file(fake_keyring, tmp_path):
    path = tmp_path / "rh.json"
    write_credentials(
        path,
        {
            "token_url": "https://auth.test/token",
            "client_id": "c",
            "refresh_token": "rt0",
        },
    )
    on_disk = json.loads(path.read_text())
    assert (
        "refresh_token" not in on_disk and on_disk["refresh_token_store"] == "keyring"
    )
    assert fake_keyring[(KEYRING_SERVICE, str(path.resolve()))] == "rt0"
    assert read_credentials(path) == {
        "token_url": "https://auth.test/token",
        "client_id": "c",
        "refresh_token": "rt0",
    }


def test_rotated_token_goes_back_to_the_keychain(fake_keyring, tmp_path):
    path = tmp_path / "rh.json"
    write_credentials(
        path,
        {
            "token_url": "https://auth.test/token",
            "client_id": "c",
            "refresh_token": "rt0",
        },
    )

    def token_endpoint(request):
        return httpx.Response(
            200,
            json={"access_token": "at1", "expires_in": 3600, "refresh_token": "rt1"},
        )

    provider = OAuthRefreshTokenProvider(
        OAuthClient("https://auth.test/token", "c"),
        "",
        refresh_token_path=path,
        http_client=httpx.Client(transport=httpx.MockTransport(token_endpoint)),
    )
    assert provider.refresh_token == "rt0"
    assert provider.token() == "at1"
    assert fake_keyring[(KEYRING_SERVICE, str(path.resolve()))] == "rt1"
    assert "rt1" not in path.read_text() and read_credentials(path)["client_id"] == "c"


def test_a_keychain_file_still_reads_after_switching_back_to_file_mode(
    fake_keyring, tmp_path, monkeypatch
):
    path = tmp_path / "rh.json"
    write_credentials(path, {"client_id": "c", "refresh_token": "rt0"})
    monkeypatch.setenv("TRADING_PLATFORM_SECRET_STORE", "file")
    assert read_credentials(path)["refresh_token"] == "rt0"


def test_missing_keychain_entry_says_to_sign_in_again(fake_keyring, tmp_path):
    path = tmp_path / "rh.json"
    path.write_text(json.dumps({"client_id": "c", "refresh_token_store": "keyring"}))
    with pytest.raises(MCPProtocolError, match="sign in again"):
        read_credentials(path)


def test_keyring_mode_without_the_package_explains(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "keyring", None)  # import fails
    monkeypatch.setenv("TRADING_PLATFORM_SECRET_STORE", "keyring")
    with pytest.raises(MCPProtocolError, match="pip install keyring"):
        write_credentials(tmp_path / "rh.json", {"refresh_token": "rt0"})


def test_unknown_secret_store_is_rejected(monkeypatch, tmp_path):
    monkeypatch.setenv("TRADING_PLATFORM_SECRET_STORE", "vault9")
    with pytest.raises(ValueError):
        write_credentials(tmp_path / "rh.json", {"refresh_token": "rt0"})
