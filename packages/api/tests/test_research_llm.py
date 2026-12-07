import pytest
from langchain_core.messages import AIMessage

from trading_platform_api.research.llm.factory import (
    LLMPair,
    LLMSettings,
    create_chat_model,
    normalize_content,
    supports_effort,
)


def test_supports_effort_by_family_and_version():
    assert supports_effort("claude-opus-5-5")
    assert supports_effort("claude-sonnet-5-5")
    assert supports_effort("claude-fable-5-2")
    assert not supports_effort("claude-haiku-5-5")
    assert not supports_effort("claude-sonnet-4-5")


def test_normalize_content_keeps_only_text_blocks():
    message = AIMessage(
        content=[
            {"type": "thinking", "thinking": "x"},
            {"type": "text", "text": "hello"},
            "tail",
        ]
    )
    assert normalize_content(message).content == "hello\ntail"


def test_settings_from_env(monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_LLM_DEEP_MODEL", "claude-fable-5-2")
    monkeypatch.setenv("TRADING_PLATFORM_LLM_MAX_TOKENS", "2000")
    monkeypatch.setenv("TRADING_PLATFORM_LLM_EFFORT", "high")
    settings = LLMSettings.from_env()
    assert settings.provider == "anthropic"
    assert settings.deep_model == "claude-fable-5-2"
    assert settings.quick_model == "claude-sonnet-5-5"
    assert settings.max_tokens == 2000
    assert settings.effort == "high"


def test_settings_reject_negative_ints(monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_LLM_MAX_RETRIES", "-1")
    with pytest.raises(ValueError):
        LLMSettings.from_env()


def test_create_anthropic_models_without_calling_the_api(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    pair = LLMPair.from_settings(
        LLMSettings(effort="high", quick_model="claude-haiku-5-5")
    )
    assert pair.deep.model == "claude-opus-5-5"
    assert pair.quick.model == "claude-haiku-5-5"
    assert pair.deep.effort == "high"
    assert getattr(pair.quick, "effort", None) is None


def test_unknown_provider_is_rejected():
    with pytest.raises(ValueError):
        create_chat_model(LLMSettings(provider="nope"), "m")
