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
