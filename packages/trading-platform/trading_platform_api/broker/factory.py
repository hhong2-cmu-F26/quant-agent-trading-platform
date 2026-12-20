from __future__ import annotations

import logging
import os

from .gateway import (
    BrokerGateway,
    HTTPMCPTransport,
    MockRobinhoodGateway,
    RobinhoodMCPGateway,
)

logger = logging.getLogger(__name__)


def build_broker_gateway_from_env(store=None) -> BrokerGateway:
    from .halt import HaltGuard

    gateway = _build_gateway(store)
    gateway.halt_guard = HaltGuard(store, gateway.broker_name)
    gateway.mandate_required = (
        bool(os.getenv("TRADING_PLATFORM_MANDATE_PATH"))
        or gateway.broker_name == "robinhood_mcp"
    )
    return gateway


def _build_gateway(store):
    mode = os.getenv("TRADING_PLATFORM_BROKER_GATEWAY", "mock").strip().lower()
    if mode in {"", "mock", "mock_robinhood"}:
        return MockRobinhoodGateway()
    if mode == "paper":
        if store is None:
            raise ValueError(
                "the paper gateway needs the repository to read stored bars"
            )
        from .paper_broker import PaperGateway

        state_path = os.getenv("TRADING_PLATFORM_PAPER_STATE_PATH")
        if not state_path:
            db_path = getattr(store, "path", None)
            if db_path is None:
                raise ValueError(
                    "set TRADING_PLATFORM_PAPER_STATE_PATH for the paper gateway's book"
                )
            state_path = os.path.splitext(str(db_path))[0] + ".paper.json"
        return PaperGateway(
            store,
            state_path,
            starting_cash=float(
                os.getenv("TRADING_PLATFORM_PAPER_STARTING_CASH", "100000")
            ),
        )
    if mode in {"robinhood_mcp", "mcp", "robinhood"}:
        gateway = RobinhoodMCPGateway(
            robinhood_transport_from_env(),
            account_number=os.getenv("ROBINHOOD_MCP_ACCOUNT_NUMBER") or None,
        )
        if store is not None:
            # Phase L: keep the live server's real reply shapes for reply_check
            from .mcp.reply_check import ReplyJournal

            gateway.reply_journal = ReplyJournal(store)
        return gateway
    raise ValueError(f"unsupported broker gateway mode: {mode}")


def robinhood_credentials_available() -> bool:
    """Whether a Robinhood MCP token, refresh token or saved sign-in is configured."""
    from .mcp.client import DEFAULT_CREDENTIALS_PATH

    return bool(
        os.getenv("ROBINHOOD_MCP_TOKEN")
        or os.getenv("TRADING_PLATFORM_MCP_TOKEN")
        or os.getenv("ROBINHOOD_MCP_REFRESH_TOKEN")
        or os.getenv("ROBINHOOD_MCP_REFRESH_TOKEN_PATH")
        or DEFAULT_CREDENTIALS_PATH.exists()
    )


def robinhood_transport_from_env() -> HTTPMCPTransport:
    """An MCP transport to Robinhood from ``ROBINHOOD_MCP_*`` or the saved sign-in."""
    endpoint = os.getenv("ROBINHOOD_MCP_ENDPOINT", RobinhoodMCPGateway.MCP_ENDPOINT)
    token = os.getenv("ROBINHOOD_MCP_TOKEN") or os.getenv("TRADING_PLATFORM_MCP_TOKEN")
    timeout = float(os.getenv("ROBINHOOD_MCP_TIMEOUT_SECONDS", "30"))
    provider = None
    refresh_token = os.getenv("ROBINHOOD_MCP_REFRESH_TOKEN")
    refresh_path = os.getenv("ROBINHOOD_MCP_REFRESH_TOKEN_PATH")
    from .mcp.client import (
        DEFAULT_CREDENTIALS_PATH,
        OAuthClient,
        OAuthRefreshTokenProvider,
        read_credentials,
    )

    token_url, client_id = (
        os.getenv("ROBINHOOD_MCP_OAUTH_TOKEN_URL"),
        os.getenv("ROBINHOOD_MCP_CLIENT_ID"),
    )
    needs_saved_sign_in = not (refresh_token and token_url and client_id)
    if needs_saved_sign_in and not refresh_path and DEFAULT_CREDENTIALS_PATH.exists():
        refresh_path = str(DEFAULT_CREDENTIALS_PATH)  # left there by mcp_login
        if token:
            # A static token expires; the saved sign-in refreshes itself, so it wins.
            logger.warning(
                "ROBINHOOD_MCP_TOKEN is set but a saved sign-in exists at %s; "
                "using the saved sign-in, which refreshes its token",
                refresh_path,
            )
    if refresh_token or refresh_path:
        stored = read_credentials(refresh_path) if refresh_path else {}
        token_url = token_url or stored.get("token_url")
        client_id = client_id or stored.get("client_id")
        if not token_url or not client_id:
            raise ValueError(
                "OAuth refresh needs ROBINHOOD_MCP_OAUTH_TOKEN_URL and ROBINHOOD_MCP_CLIENT_ID "
                "(or a credentials file from python -m trading_platform_api.broker.mcp.login)"
            )
        if not (refresh_token or stored.get("refresh_token")):
            raise ValueError(
                f"no refresh token in {refresh_path}; run python -m trading_platform_api.broker.mcp.login"
            )
        client = OAuthClient(
            token_url,
            client_id,
            client_secret=os.getenv("ROBINHOOD_MCP_CLIENT_SECRET"),
            scope=os.getenv("ROBINHOOD_MCP_OAUTH_SCOPE") or stored.get("scope"),
            resource=stored.get("resource"),
        )
        provider = OAuthRefreshTokenProvider(
            client, refresh_token or "", refresh_token_path=refresh_path
        )
    return HTTPMCPTransport(
        endpoint,
        auth=provider if provider is not None else token,
        timeout_seconds=timeout,
    )
