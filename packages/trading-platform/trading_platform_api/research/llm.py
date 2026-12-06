# Adapted from TradingAgents tradingagents/llm_clients/{factory,base_client,anthropic_client}.py
# (Apache-2.0, upstream 8b22d43). Modified for quant-agent-trading-platform:
# Anthropic first, settings from TRADING_PLATFORM_* env vars. See third_party/README.md.
"""Chat model construction for the research agents."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any

DEFAULT_DEEP_MODEL = "claude-opus-5-5"
DEFAULT_QUICK_MODEL = "claude-sonnet-5-5"

_EFFORT_MODEL = re.compile(r"^claude-(opus|sonnet|fable)-(\d+)(?:-(\d+))?$")
_EFFORT_MIN_VERSION = {"opus": (4, 5), "sonnet": (4, 6), "fable": (5, 0)}


def supports_effort(model: str) -> bool:
    """Whether Anthropic accepts the ``effort`` parameter for this model (Haiku never does)."""
    match = _EFFORT_MODEL.match(model.lower())
    if not match:
        return False
    version = (int(match.group(2)), int(match.group(3) or 0))
    return version >= _EFFORT_MIN_VERSION[match.group(1)]


def normalize_content(response):
    """Join a response's text blocks into one string, dropping thinking/tool blocks."""
    content = getattr(response, "content", None)
    if isinstance(content, list):
        texts = [
            item.get("text", "")
            if isinstance(item, dict) and item.get("type") == "text"
            else item
            if isinstance(item, str)
            else ""
            for item in content
        ]
        response.content = "\n".join(t for t in texts if t)
    return response


def _env_int(name: str, default: int | None) -> int | None:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    value = int(raw)
    if value < 0:
        raise ValueError(f"{name} must be >= 0")
    return value


def _env_float(name: str, default: float | None) -> float | None:
    raw = os.getenv(name)
    return default if raw is None or raw == "" else float(raw)


@dataclass(frozen=True)
class LLMSettings:
    provider: str = "anthropic"
    deep_model: str = DEFAULT_DEEP_MODEL
    quick_model: str = DEFAULT_QUICK_MODEL
    max_tokens: int | None = 8_000
    temperature: float | None = None
    max_retries: int | None = 2
    timeout_seconds: float | None = 120.0
    effort: str | None = None
    base_url: str | None = None
    # Run guards (see research/budget.py): None disables each limit.
    daily_token_budget: int | None = None
    max_run_seconds: float | None = 1_800.0
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_env(cls) -> "LLMSettings":
        prefix = "TRADING_PLATFORM_LLM_"
        return cls(
            provider=os.getenv(prefix + "PROVIDER", "anthropic").lower(),
            deep_model=os.getenv(prefix + "DEEP_MODEL", DEFAULT_DEEP_MODEL),
            quick_model=os.getenv(prefix + "QUICK_MODEL", DEFAULT_QUICK_MODEL),
            max_tokens=_env_int(prefix + "MAX_TOKENS", 8_000),
            temperature=_env_float(prefix + "TEMPERATURE", None),
            max_retries=_env_int(prefix + "MAX_RETRIES", 2),
            timeout_seconds=_env_float(prefix + "TIMEOUT_SECONDS", 120.0),
            effort=os.getenv(prefix + "EFFORT") or None,
            base_url=os.getenv(prefix + "BASE_URL") or None,
            daily_token_budget=_env_int(prefix + "DAILY_TOKEN_BUDGET", None),
            max_run_seconds=_env_float(prefix + "MAX_RUN_SECONDS", 1_800.0),
        )


def create_chat_model(settings: LLMSettings, model: str) -> Any:
    """A LangChain chat model for ``model``; provider SDKs are imported lazily."""
    kwargs: dict[str, Any] = {"model": model}
    if settings.base_url:
        kwargs["base_url"] = settings.base_url
    for key, value in (
        ("max_tokens", settings.max_tokens),
        ("temperature", settings.temperature),
        ("max_retries", settings.max_retries),
        ("timeout", settings.timeout_seconds),
    ):
        if value is not None:
            kwargs[key] = value
    kwargs.update(settings.extra)

    if settings.provider == "anthropic":
        from langchain_anthropic import ChatAnthropic

        class NormalizedChatAnthropic(ChatAnthropic):
            def invoke(self, input, config=None, **kw):
                return normalize_content(super().invoke(input, config, **kw))

        if settings.effort and supports_effort(model):
            kwargs["effort"] = settings.effort
        return NormalizedChatAnthropic(**kwargs)

    if settings.provider == "scripted":
        from .scripted import ScriptedChatModel

        return ScriptedChatModel(model=model)

    # Every other provider goes through the vendored upstream clients: Google,
    # Azure OpenAI, Bedrock, OpenAI and the OpenAI-compatible hosts (xAI, DeepSeek,
    # Qwen, GLM, MiniMax, OpenRouter, Mistral, Kimi, Groq, NVIDIA, Ollama, ...).
    from .llm_clients import create_llm_client

    client_kwargs = provider_kwargs(settings)
    try:
        return create_llm_client(
            settings.provider, model, settings.base_url, **client_kwargs
        ).get_llm()
    except ImportError as exc:
        raise ValueError(
            f"provider {settings.provider!r} needs its LangChain package: {exc}. "
            "Install the shared package with its providers extra."
        ) from exc


def provider_kwargs(settings: LLMSettings) -> dict[str, Any]:
    """Settings in the keyword names the upstream clients take, per provider."""
    provider = settings.provider
    kwargs: dict[str, Any] = {}
    if settings.temperature is not None:
        kwargs["temperature"] = settings.temperature
    if settings.max_retries is not None:
        kwargs["max_retries"] = settings.max_retries
    if settings.timeout_seconds is not None:
        kwargs["timeout"] = settings.timeout_seconds
    if settings.max_tokens is not None:
        kwargs["max_output_tokens" if provider == "google" else "max_tokens"] = (
            settings.max_tokens
        )
    if settings.effort:
        # One knob, each provider's own name for it.
        if provider == "google":
            kwargs["thinking_level"] = settings.effort
        elif provider in {"openai", "azure"}:
            kwargs["reasoning_effort"] = settings.effort
    kwargs.update(settings.extra)
    return kwargs


@dataclass
class LLMPair:
    """The two model tiers the agents use: deep for judges, quick for everyone else."""

    deep: Any
    quick: Any

    @classmethod
    def from_settings(cls, settings: LLMSettings | None = None) -> "LLMPair":
        settings = settings or LLMSettings.from_env()
        return cls(
            deep=create_chat_model(settings, settings.deep_model),
            quick=create_chat_model(settings, settings.quick_model),
        )
