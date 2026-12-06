import pytest
from langchain_core.messages import AIMessage

from test_research_graph import scripted_pair
from test_research_service import make_service
from trading_platform_api.research.budget import BudgetExceeded, RunGuard, tokens_spent_today
from trading_platform_api.research.llm import LLMSettings
from trading_platform_api.store import InMemoryStore


def metered_pair():
    llms = scripted_pair()
    for model in (llms.deep, llms.quick):
        inner = model.responder

        def responder(messages, tools, inner=inner):
            reply = inner(messages, tools)
            message = reply if isinstance(reply, AIMessage) else AIMessage(content=str(reply))
            message.usage_metadata = {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110}
            return message

        object.__setattr__(model, "responder", responder)
    return llms


def service(store, **settings):
    svc = make_service(store, llms=metered_pair())
    svc.settings = LLMSettings(provider="scripted", **settings)
    return svc


def test_run_records_token_usage_and_call_digests():
    store = InMemoryStore()
    run = service(store).analyze("AAPL", trade_date="2025-01-02", analysts=["market"])
    assert run.usage["call_count"] > 0
    assert run.usage["total_tokens"] == 110 * run.usage["call_count"]
    assert len(run.usage["calls"][0]["prompt_sha256"]) == 64
    assert tokens_spent_today(store) == run.usage["total_tokens"]
    completed = [e for e in store.list_audit_events() if e["event_type"] == "research_run_completed"][-1]
    assert completed["payload"]["total_tokens"] == run.usage["total_tokens"]


def test_daily_budget_stops_a_run_midway_then_refuses_new_ones():
    store = InMemoryStore()
    svc = service(store, daily_token_budget=300)
    with pytest.raises(BudgetExceeded):
        svc.analyze("AAPL", trade_date="2025-01-02", analysts=["market"])
    failed = store.list_research_runs()[0]
    assert failed.status == "failed" and "budget" in failed.error and failed.usage["total_tokens"] >= 300
    with pytest.raises(BudgetExceeded, match="used today"):
        svc.analyze("AAPL", trade_date="2025-01-03", analysts=["market"])
    assert len(store.list_research_runs()) == 1
    assert store.list_audit_events()[-1]["event_type"] == "research_budget_exhausted"


def test_run_time_limit():
    ticks = iter([0.0, 5.0, 11.0])
    guard = RunGuard(max_run_seconds=10, clock=lambda: next(ticks))
    guard.check()
    with pytest.raises(BudgetExceeded, match="time limit"):
        guard.check()


def test_settings_from_env(monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_LLM_DAILY_TOKEN_BUDGET", "500000")
    monkeypatch.setenv("TRADING_PLATFORM_LLM_MAX_RUN_SECONDS", "600")
    settings = LLMSettings.from_env()
    assert settings.daily_token_budget == 500000 and settings.max_run_seconds == 600
