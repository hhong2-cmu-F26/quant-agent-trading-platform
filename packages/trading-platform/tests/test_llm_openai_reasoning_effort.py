"""OpenAI ``reasoning_effort`` is gated to reasoning models.

Non-reasoning OpenAI models (gpt-4.1, gpt-4o, ...) 400 with "Unsupported
parameter: 'reasoning.effort'". The client must drop the kwarg for those rather
than forward it and crash the run. The GPT-5 family and the o-series accept it.
"""

import pytest

from trading_platform_api.research.llm.clients.openai_client import (
    OpenAIClient,
    _accepts_reasoning_effort,
    _supports_reasoning_effort,
)


@pytest.mark.parametrize(
    "model,expected",
    [
        ("gpt-5.5", True),
        ("gpt-5.4", True),
        ("gpt-5.4-mini", True),
        ("gpt-5.5-pro", True),
        ("gpt-6-astra", True),
        ("o1", True),
        ("o3-mini", True),
        ("gpt-4.1", False),
        ("gpt-4o", False),
        ("gpt-4o-mini", False),
        ("gpt-3.5-turbo", False),
        ("gpt-10", True),
        ("gpt-5foo", False),
        ("gpt-60x", False),
        ("o3rd-party", False),
    ],
)
def test_supports_reasoning_effort(model, expected):
    assert _supports_reasoning_effort(model) is expected


def _effort_on(model, monkeypatch):
    # A fake key lets get_llm() construct the client without a network call.
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    llm = OpenAIClient(model, provider="openai", reasoning_effort="low").get_llm()
    return getattr(llm, "reasoning_effort", None)


def test_reasoning_model_receives_effort(monkeypatch):
    assert _effort_on("gpt-5.4-mini", monkeypatch) == "low"


def test_non_reasoning_model_drops_effort(monkeypatch):
    # gpt-4.1 would 400 with reasoning_effort — it must be dropped.
    assert _effort_on("gpt-4.1", monkeypatch) is None


# DeepSeek's thinking models take reasoning_effort under their own IDs, which
# the OpenAI name pattern doesn't match (api-docs.deepseek.com/guides/thinking_mode).
@pytest.mark.parametrize(
    "provider,model,expected",
    [
        ("deepseek", "deepseek-flash", True),
        ("deepseek", "deepseek-v4-flash", True),
        ("deepseek", "deepseek-v4-pro", True),
        ("deepseek", "deepseek-chat", False),
        ("openai", "deepseek-flash", False),
        ("openai", "gpt-5.4-mini", True),
    ],
)
def test_accepts_reasoning_effort(provider, model, expected):
    assert _accepts_reasoning_effort(provider, model) is expected


def test_deepseek_flash_sends_effort(monkeypatch):
    from langchain_core.messages import HumanMessage

    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    llm = OpenAIClient(
        "deepseek-flash", provider="deepseek", reasoning_effort="max"
    ).get_llm()
    payload = llm._get_request_payload([HumanMessage("hi")])
    assert payload["model"] == "deepseek-flash"
    assert payload["reasoning_effort"] == "max"


def test_deepseek_chat_drops_effort(monkeypatch):
    # The retired non-thinking alias has no reasoning_effort to take.
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    llm = OpenAIClient(
        "deepseek-chat", provider="deepseek", reasoning_effort="high"
    ).get_llm()
    assert getattr(llm, "reasoning_effort", None) is None
