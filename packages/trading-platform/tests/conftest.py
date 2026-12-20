import pytest


@pytest.fixture(autouse=True)
def offline_vendors(monkeypatch):
    """Unit tests never reach the external research vendors; integration tests opt back in."""
    monkeypatch.setenv(
        "TRADING_PLATFORM_DISABLED_VENDORS",
        "sec_edgar,alpha_vantage,fred,polymarket,reddit,stocktwits,robinhood",
    )


_LLM_KEY_VARS = (
    "OPENAI_API_KEY",
    "GOOGLE_API_KEY",
    "ANTHROPIC_API_KEY",
    "XAI_API_KEY",
    "DEEPSEEK_API_KEY",
    "DASHSCOPE_API_KEY",
    "DASHSCOPE_CN_API_KEY",
    "ZHIPU_API_KEY",
    "ZHIPU_CN_API_KEY",
    "MINIMAX_API_KEY",
    "MINIMAX_CN_API_KEY",
    "OPENROUTER_API_KEY",
    "AZURE_OPENAI_API_KEY",
)


@pytest.fixture(autouse=True)
def placeholder_llm_keys(request, monkeypatch):
    """The ported provider tests build clients, which refuse to start without a key."""
    import os

    if request.node.fspath.basename.startswith("test_llm_"):
        for name in _LLM_KEY_VARS:
            monkeypatch.setenv(name, os.environ.get(name) or "placeholder")


@pytest.fixture(autouse=True)
def no_saved_broker_sign_in(monkeypatch, tmp_path_factory):
    """A real sign-in saved by mcp_login on this machine must not reach the tests."""
    from trading_platform_api.broker.mcp import client as mcp_client

    monkeypatch.delenv("TRADING_PLATFORM_NOTIFICATIONS", raising=False)
    monkeypatch.delenv("TRADING_PLATFORM_MANDATE_PATH", raising=False)
    isolated = tmp_path_factory.mktemp("creds")
    monkeypatch.setenv("TRADING_PLATFORM_DB_PATH", str(isolated / "offline.db"))
    monkeypatch.setattr(
        mcp_client,
        "DEFAULT_CREDENTIALS_PATH",
        isolated / "robinhood_mcp.json",
    )
    for name in (
        "ROBINHOOD_MCP_TOKEN",
        "ROBINHOOD_MCP_REFRESH_TOKEN",
        "ROBINHOOD_MCP_REFRESH_TOKEN_PATH",
        "ROBINHOOD_MCP_CLIENT_ID",
        "ROBINHOOD_MCP_OAUTH_TOKEN_URL",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def permit_equity(tmp_path, monkeypatch):
    """Authorize the adapter payload tests without broker discovery or live I/O."""
    import json
    from trading_platform_api.core.store import InMemoryStore
    from trading_platform_api.core.models import OrderProposal, ProposalStatus
    from trading_platform_api.trading.mandate import (
        MandateGuard,
        MarketSnapshot,
        _book_version,
    )

    path = tmp_path / "mandate.json"
    path.write_text(
        json.dumps(
            {
                "max_trades_per_day": 1,
                "max_total_exposure": 1000,
                "allowed_instruments": ["equity"],
                "universe": {"min_price": 1, "min_average_daily_dollar_volume": 0},
                "consent": {
                    "approved_by": "test",
                    "account": "5RH00001",
                    "broker": "robinhood_mcp",
                    "expires_at": "2099-01-01T00:00:00Z",
                },
            }
        )
    )
    monkeypatch.setenv("TRADING_PLATFORM_MANDATE_PATH", str(path))

    def permit(gateway, proposal=None):
        store = InMemoryStore()
        proposal = proposal or OrderProposal(
            agent_id="test",
            symbol="AAPL",
            side="buy",
            quantity=1,
            order_type="limit",
            limit_price=100,
        )
        proposal.status = ProposalStatus.APPROVED_FOR_EXECUTION
        store.add_proposal(proposal)
        return MandateGuard(store, gateway).authorize(
            proposal, MarketSnapshot(_book_version(store), quote=100), "5RH00001"
        )

    return permit
