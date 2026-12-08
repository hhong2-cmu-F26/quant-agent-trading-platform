import pytest

from trading_platform_api.research.llm.factory import (
    LLMSettings,
    create_chat_model,
    provider_kwargs,
)


def test_google_gets_its_own_token_and_thinking_names():
    kwargs = provider_kwargs(
        LLMSettings(provider="google", max_tokens=4000, effort="low")
    )
    assert (
        kwargs["max_output_tokens"] == 4000
        and kwargs["thinking_level"] == "low"
        and "max_tokens" not in kwargs
    )
    assert (
        provider_kwargs(LLMSettings(provider="openai", effort="high"))[
            "reasoning_effort"
        ]
        == "high"
    )


def test_other_providers_build_through_the_vendored_clients():
    google = create_chat_model(LLMSettings(provider="google"), "gemini-3.5-flash")
    assert type(google).__name__ == "NormalizedChatGoogleGenerativeAI"
    deepseek = create_chat_model(LLMSettings(provider="deepseek"), "deepseek-chat")
    assert (
        "ChatOpenAI" in type(deepseek).__mro__[1].__name__
        or "OpenAI" in type(deepseek).__name__
    )


def test_deepseek_effort_maps_onto_its_three_levels():
    def effort(level):
        return provider_kwargs(LLMSettings(provider="deepseek", effort=level))[
            "reasoning_effort"
        ]

    assert [
        effort(x) for x in ("minimal", "low", "medium", "high", "xhigh", "max")
    ] == [
        "low",
        "low",
        "high",
        "high",
        "high",
        "max",
    ]
    assert effort("HIGH") == "high"


def test_deepseek_flash_builds_with_effort(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    model = create_chat_model(
        LLMSettings(provider="deepseek", effort="medium"), "deepseek-flash"
    )
    assert type(model).__name__ == "DeepSeekChatOpenAI"
    assert model.model_name == "deepseek-flash"
    assert model.reasoning_effort == "high"


def test_unknown_deepseek_effort_is_left_out():
    # DeepSeek's Chat Completions API takes only low, high and max; an unknown
    # value would fail every call, so it is dropped with a warning instead.
    with pytest.warns(RuntimeWarning, match="isn't a DeepSeek level"):
        kwargs = provider_kwargs(LLMSettings(provider="deepseek", effort="none"))
    assert "reasoning_effort" not in kwargs
