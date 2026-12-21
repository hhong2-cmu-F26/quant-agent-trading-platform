import pytest

from trading_platform_api.core.env import env_flag, env_float, env_int


@pytest.mark.parametrize(
    "raw, default, expected",
    [
        (None, True, True),
        (None, False, False),
        ("", True, True),
        ("1", False, True),
        (" Yes ", False, True),
        ("on", False, True),
        ("0", True, False),
        ("FALSE", True, False),
        ("off", True, False),
        ("maybe", True, True),
        ("maybe", False, False),
    ],
)
def test_env_flag(monkeypatch, raw, default, expected):
    if raw is None:
        monkeypatch.delenv("TP_TEST_FLAG", raising=False)
    else:
        monkeypatch.setenv("TP_TEST_FLAG", raw)
    assert env_flag("TP_TEST_FLAG", default) is expected


@pytest.mark.parametrize("raw, expected", [("", True), ("maybe", False), ("on", True)])
def test_env_flag_invalid_value_for_a_safety_switch(monkeypatch, raw, expected):
    monkeypatch.setenv("TP_TEST_FLAG", raw)
    assert env_flag("TP_TEST_FLAG", True, invalid=False) is expected


def test_auto_submit_typo_stays_off_on_a_simulated_broker(monkeypatch):
    from trading_platform_api.trading.execution_policy import ExecutionPolicyConfig

    monkeypatch.setenv("TRADING_PLATFORM_BROKER_GATEWAY", "paper")
    monkeypatch.setenv("TRADING_PLATFORM_ALLOW_AUTO_SUBMIT", "disable")
    assert ExecutionPolicyConfig.from_env().allow_auto_submit is False
    monkeypatch.delenv("TRADING_PLATFORM_ALLOW_AUTO_SUBMIT")
    assert ExecutionPolicyConfig.from_env().allow_auto_submit is False


def test_env_numbers(monkeypatch):
    monkeypatch.setenv("TP_TEST_INT", "")
    assert env_int("TP_TEST_INT", 7) == 7
    monkeypatch.setenv("TP_TEST_INT", "3")
    assert env_int("TP_TEST_INT", 7) == 3
    monkeypatch.setenv("TP_TEST_INT", "-1")
    with pytest.raises(ValueError):
        env_int("TP_TEST_INT", 7)
    monkeypatch.setenv("TP_TEST_FLOAT", "0.5")
    assert env_float("TP_TEST_FLOAT", None) == 0.5
