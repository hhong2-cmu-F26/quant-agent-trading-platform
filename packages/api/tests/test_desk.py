import pytest
from langchain_core.messages import AIMessage

from trading_platform_api.assistants.readonly_agent import AgentLimits
from trading_platform_api.assistants.desk import DeskAgent, build_tools
from trading_platform_api.core.models import (
    EVAL_AGENT_PREFIX,
    DecisionOutcome,
    OrderProposal,
    OrderSide,
    OrderType,
    ResearchRun,
    ResearchRunStatus,
)
from trading_platform_api.research.llm.budget import (
    DESK_USAGE_EVENT,
    budget_day,
    tokens_spent_today,
)
from trading_platform_api.research.llm.scripted import ScriptedChatModel
from trading_platform_api.core.sqlite_store import SQLiteStore
from trading_platform_api.core.store import InMemoryStore


def seed(store):
    proposal = store.add_proposal(
        OrderProposal(
            agent_id="agent_desk",
            symbol="NVDA",
            side=OrderSide.BUY,
            quantity=3,
            order_type=OrderType.LIMIT,
            limit_price=120.5,
            rationale="Data-center demand beat estimates.",
        )
    )
    run = store.save_research_run(
        ResearchRun(
            symbol="NVDA",
            trade_date="2024-06-03",
            status=ResearchRunStatus.COMPLETED,
            rating="Buy",
            final_decision="Buy NVDA: data-center revenue grew 427% year over year.",
            portfolio_decision={"action": "buy", "quantity": 3},
            proposal_id=proposal.id,
        )
    )
    store.save_research_run(
        ResearchRun(
            symbol="NVDA",
            trade_date="2024-06-03",
            agent_id=f"{EVAL_AGENT_PREFIX}golden",
            rating="Sell",
        )
    )
    store.save_decision_outcome(
        DecisionOutcome(
            research_run_id=run.id,
            symbol="NVDA",
            trade_date="2024-06-03",
            rating="Buy",
            benchmark="SPY",
            holding_days=5,
            raw_return=0.04,
            benchmark_return=0.01,
            alpha_return=0.03,
            resolution_date="2024-06-10",
        )
    )
    return run, proposal


def desk_model(claim=None):
    """Lists NVDA runs, opens the decision, then answers."""

    def responder(messages, tools):
        called = [m for m in messages if getattr(m, "type", "") == "tool"]
        if not called:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "list_research_runs",
                        "args": {"symbol": "nvda", "date_from": "2024-06-03"},
                        "id": "c1",
                    }
                ],
            )
        if len(called) == 1:
            run_id = called[0].content.split('"id": "')[1].split('"')[0]
            return AIMessage(
                content="",
                tool_calls=[
                    {"name": "get_research_run", "args": {"run_id": run_id}, "id": "c2"}
                ],
            )
        return "Found it."

    def structured(schema, prompt):
        return {
            "answer": "We bought NVDA on 2024-06-03 on data-center growth [E2].",
            "confidence": "high",
            "claims": [
                claim
                or {
                    "text": "Data-center revenue grew 427% year over year [E2].",
                    "evidence": ["E2"],
                }
            ],
        }

    return ScriptedChatModel(responder=responder, structured_responder=structured)


@pytest.mark.parametrize("store_kind", ["memory", "sqlite"])
def test_desk_answers_with_checked_citations(store_kind, tmp_path):
    store = (
        InMemoryStore()
        if store_kind == "memory"
        else SQLiteStore(str(tmp_path / "desk.db"))
    )
    run, _ = seed(store)
    record = DeskAgent(store, desk_model).ask(
        "Why did we buy NVDA on the 3rd?", asked_by="ops"
    )
    assert record.error is None
    assert record.answer["confidence"] == "high"
    assert [e["tool"] for e in record.evidence] == [
        "list_research_runs",
        "get_research_run",
    ]
    # The eval replay run stays out of what the desk sees.
    assert EVAL_AGENT_PREFIX not in record.evidence[0]["text"]
    assert run.id in record.evidence[0]["text"]
    assert record.evidence_gate["passed"] is True
    assert store.get_desk_question(record.id).answer == record.answer
    assert [q.id for q in store.list_desk_questions()] == [record.id]
    events = [e["event_type"] for e in store.list_audit_events()]
    assert "desk_question_answered" in events


def test_a_figure_the_evidence_does_not_hold_fails_the_check():
    store = InMemoryStore()
    seed(store)
    record = DeskAgent(
        store,
        lambda: desk_model({"text": "Revenue grew 900% [E2].", "evidence": ["E2"]}),
    ).ask("Why did we buy NVDA?")
    assert record.evidence_gate["passed"] is False


def test_desk_tokens_count_toward_the_daily_budget():
    store = InMemoryStore()
    seed(store)
    before = tokens_spent_today(store)
    DeskAgent(store, desk_model).ask("Why did we buy NVDA?")
    usage = [
        e for e in store.list_audit_events() if e["event_type"] == DESK_USAGE_EVENT
    ]
    assert len(usage) == 1
    # The scripted model reports no tokens, so count a recorded event directly.
    store.audit(
        DESK_USAGE_EVENT,
        budget_date=budget_day(),
        total_tokens=1234,
    )
    assert tokens_spent_today(store) == before + 1234


def test_an_exhausted_budget_is_kept_on_the_question():
    store = InMemoryStore()
    seed(store)
    store.audit(
        DESK_USAGE_EVENT,
        budget_date=budget_day(),
        total_tokens=1_000_000,
    )
    record = DeskAgent(store, desk_model, AgentLimits(daily_token_budget=10)).ask(
        "Why did we buy NVDA?"
    )
    assert record.answer is None
    assert record.error.startswith("BudgetExceeded")


def test_a_provider_error_is_kept_and_bad_questions_are_refused():
    store = InMemoryStore()

    def broken():
        raise RuntimeError("401 invalid api key")

    record = DeskAgent(store, broken).ask("What happened today?")
    assert record.error == "RuntimeError: 401 invalid api key"
    with pytest.raises(ValueError, match="required"):
        DeskAgent(store, broken).ask("  ")
    with pytest.raises(ValueError, match="characters"):
        DeskAgent(store, broken).ask("x" * 5000)


def test_tools_read_proposals_outcomes_and_audit():
    store = InMemoryStore()
    run, proposal = seed(store)
    store.audit("proposal_created", proposal_id=proposal.id, symbol="NVDA")
    tools = {t.name: t for t in build_tools(store)}
    assert proposal.id in tools["get_proposals"].invoke({"symbol": "nvda"})
    assert "120.5" in tools["get_proposals"].invoke({"proposal_id": proposal.id})
    assert "0.03" in tools["get_outcomes"].invoke({"research_run_id": run.id})
    assert "no outcome" in tools["get_outcomes"].invoke({"research_run_id": "x"})
    assert proposal.id in tools["get_audit_events"].invoke({"contains": "NVDA"})
    assert "427%" in tools["get_research_run"].invoke({"run_id": run.id})
    assert "no research run" in tools["get_research_run"].invoke({"run_id": "nope"})
    assert "<no matching research runs>" == tools["list_research_runs"].invoke(
        {"symbol": "NVDA", "date_to": "2024-01-01"}
    )
    assert '"positions": []' in tools["get_positions"].invoke({})


def test_desk_routes(tmp_path, monkeypatch):
    import importlib

    from fastapi.testclient import TestClient

    monkeypatch.setenv("TRADING_PLATFORM_DB_PATH", str(tmp_path / "api.db"))
    import trading_platform_api.api.wiring as wiring
    from trading_platform_api.main import app

    wiring = importlib.reload(wiring)
    seed(wiring.repository)
    monkeypatch.setattr(
        wiring,
        "desk_agent",
        lambda: DeskAgent(wiring.repository, desk_model),
    )
    client = TestClient(app)
    answered = client.post(
        "/desk/questions", json={"question": "Why did we buy NVDA?"}
    ).json()
    assert answered["evidence_gate"]["passed"] is True
    listed = client.get("/desk/questions").json()["questions"]
    assert listed[0]["id"] == answered["id"] and "evidence" not in listed[0]
    assert len(client.get(f"/desk/questions/{answered['id']}").json()["evidence"]) == 2
    assert client.get("/desk/questions/nope").status_code == 404
    assert client.post("/desk/questions", json={"question": ""}).status_code == 400


def test_tools_handle_case_dates_and_eval_runs():
    store = InMemoryStore()
    run, proposal = seed(store)
    store.audit("proposal_created", proposal_id=proposal.id, symbol="NVDA")
    replay = next(r for r in store.list_research_runs() if r.agent_id)
    tools = {t.name: t for t in build_tools(store)}
    assert proposal.id in tools["get_audit_events"].invoke({"contains": "nvda"})
    assert run.id in tools["list_research_runs"].invoke(
        {"date_from": "2024-06-03T00:00:00", "date_to": "2024-06-03"}
    )
    assert tools["list_research_runs"].invoke({"date_from": "June 3"}) == (
        "<dates must be YYYY-MM-DD>"
    )
    assert "eval replay" in tools["get_research_run"].invoke({"run_id": replay.id})


def test_a_failed_run_keeps_the_evidence_it_read():
    store = InMemoryStore()
    seed(store)
    model = desk_model()
    answer_with_tools = model.responder

    def failing(messages, tools):
        if sum(getattr(m, "type", "") == "tool" for m in messages) == 2:
            raise RuntimeError("provider timed out")
        return answer_with_tools(messages, tools)

    model.responder = failing
    record = DeskAgent(store, lambda: model).ask("Why did we buy NVDA?")
    assert record.error == "RuntimeError: provider timed out"
    assert [e["tool"] for e in record.evidence] == [
        "list_research_runs",
        "get_research_run",
    ]
