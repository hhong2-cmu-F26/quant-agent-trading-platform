import pytest

from trading_platform_api.trading.execution_policy import ExecutionPolicyConfig


@pytest.mark.parametrize(
    "broker,flag,expected",
    [
        ("mock", None, False),
        ("paper", None, False),
        ("robinhood_mcp", None, False),
        ("robinhood_mcp", "true", False),
        ("paper", "false", False),
    ],
)
def test_environment_cannot_grant_automatic_approval(
    monkeypatch, broker, flag, expected
):
    monkeypatch.setenv("TRADING_PLATFORM_BROKER_GATEWAY", broker)
    if flag is None:
        monkeypatch.delenv("TRADING_PLATFORM_ALLOW_AUTO_SUBMIT", raising=False)
    else:
        monkeypatch.setenv("TRADING_PLATFORM_ALLOW_AUTO_SUBMIT", flag)
    assert ExecutionPolicyConfig.from_env().allow_auto_submit is expected


def test_notional_limit_from_env(monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_MAX_REVIEWED_NOTIONAL", "250")
    assert ExecutionPolicyConfig.from_env().max_reviewed_notional == 250
