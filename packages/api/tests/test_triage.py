from datetime import UTC, datetime, timedelta

import pytest
from langchain_core.messages import AIMessage

from test_research_service import make_service
from trading_platform_api.ops.agent_os import AgentOS
from trading_platform_api.broker.gateway import MockRobinhoodGateway
from trading_platform_api.core.market_data import PriceBar
from trading_platform_api.core.models import (
    CaseReview,
    Agent,
    AgentRole,
    AgentTask,
    BrokerOrderSnapshot,
    BrokerOrderStatus,
    BrokerReview,
    IncidentStatus,
    LiveSafetyIssue,
    LiveSafetyReport,
    OrderProposal,
    OrderSide,
    OrderType,
    SafetySeverity,
)
from trading_platform_api.trading.orders import OrderWorkflow
from trading_platform_api.research.llm.budget import TRIAGE_USAGE_EVENT
from trading_platform_api.research.llm.factory import LLMPair
from trading_platform_api.research.llm.scripted import ScriptedChatModel, messages_text
from trading_platform_api.trading.risk import RiskEngine
from trading_platform_api.core.sqlite_store import SQLiteStore
from trading_platform_api.core.store import InMemoryStore
from trading_platform_api.assistants.triage.agent import (
    RecordedResults,
    TriageAgent,
    build_tools,
)
from trading_platform_api.assistants.triage.evals import (
    review_triage_case,
    run_triage_eval,
)
from trading_platform_api.assistants.triage.incidents import (
    IncidentService,
    error_signature,
)
from trading_platform_api.ops.worker import build_default_worker


def triage_model(category="stale_or_missing_data", claim=None):
    """Looks up the failing task, then the bars it needed, then answers."""

    def responder(messages, tools):
        called = [m for m in messages if getattr(m, "type", "") == "tool"]
        if len(called) == 0:
            task_id = next(
                (
                    line.split('"task_id": "')[1].split('"')[0]
                    for line in messages_text(messages).splitlines()
                    if '"task_id": "' in line
                ),
                "task_missing",
            )
            return AIMessage(
                content="",
                tool_calls=[
                    {"name": "get_task", "args": {"task_id": task_id}, "id": "c1"}
                ],
            )
        if len(called) == 1:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "get_price_bars",
                        "args": {"symbol": "AAPL", "limit": 3},
                        "id": "c2",
                    }
                ],
            )
        return "The bars stop before the run date."

    def structured(schema, prompt):
        return {
            "likely_cause": "AAPL bars are not stored up to the run date.",
            "cause_category": category,
            "next_step": "Re-ingest AAPL bars, then rerun the task.",
            "next_step_action": "reingest_bars",
            "confidence": "medium",
            "claims": [
                claim
                or {
                    "text": "The latest stored AAPL bar is dated 2024-06-10 [E3].",
                    "evidence": ["E3"],
                }
            ],
        }

    return ScriptedChatModel(responder=responder, structured_responder=structured)


def add_bars(store):
    start = datetime(2024, 6, 1, tzinfo=UTC)
    store.save_price_bars(
        [
            PriceBar(
                symbol="AAPL",
                timestamp=start + timedelta(days=i),
                open=100,
                high=101,
                low=99,
                close=100 + i,
            )
            for i in range(10)
        ]
    )


def failed_task(
    store, kind="research.analyze", error="no bars for AAPL after 2024-06-10"
):
    agent = next(iter(store.list_agents()), None) or AgentOS(store).register_agent(
        Agent(name="desk", role=AgentRole.MARKET_RESEARCH)
    )
    task = store.add_task(
        AgentTask(agent_id=agent.id, kind=kind, payload={"symbol": "AAPL"})
    )
    task.status, task.error = "failed", error
    return store.save_task(task)


def report(*issues):
    return LiveSafetyReport(
        passed=not issues, issue_count=len(issues), issues=list(issues)
    )


def issue(code, severity=SafetySeverity.ERROR):
    return LiveSafetyIssue(code=code, severity=severity, message=f"{code} found")


def test_error_signature_masks_ids_and_numbers():
    assert error_signature(
        "proposal_0123456789abcdef failed after 3.5 s\ntrace"
    ) == error_signature("proposal_fedcba9876543210 failed after 12 s")


@pytest.mark.parametrize("store_kind", ["memory", "sqlite"])
def test_scan_opens_one_incident_per_problem_and_queues_a_diagnosis(
    store_kind, tmp_path
):
    store = (
        InMemoryStore() if store_kind == "memory" else SQLiteStore(tmp_path / "t.db")
    )
    first = failed_task(store)
    service = IncidentService(store)
    [incident] = service.scan()
    assert incident.kind == "task_failed" and incident.sources == [f"task:{first.id}"]
    assert incident.details["error"] == first.error
    diagnose = [t for t in store.list_tasks(limit=100) if t.kind == "triage.diagnose"]
    assert [t.payload for t in diagnose] == [{"incident_id": incident.id}]
    assert store.get_agent(diagnose[0].agent_id).name == "triage"

    second = failed_task(store)
    failed_task(store, kind="triage.diagnose", error="boom")  # never triaged itself
    assert service.scan() == [] and service.scan() == []
    again = store.get_incident(incident.id)
    assert again.occurrences == 2 and f"task:{second.id}" in again.sources
    queued = store.list_tasks(status="pending", limit=100)
    assert len([t for t in queued if t.kind == "triage.diagnose"]) == 1

    service.resolve(incident.id, "stale_or_missing_data", "bars missing")
    failed_task(store)
    assert len(service.scan()) == 1  # a resolved problem that comes back is new


def test_scan_finds_broker_rejections():
    store = InMemoryStore()
    proposal = store.add_proposal(
        OrderProposal(
            agent_id="a",
            symbol="AAPL",
            side=OrderSide.BUY,
            quantity=1,
            order_type=OrderType.LIMIT,
            limit_price=100,
            broker_review=BrokerReview(approved=False, warnings=["not tradable"]),
        )
    )
    store.save_broker_order(
        BrokerOrderSnapshot(
            broker_order_id="b1",
            proposal_id=proposal.id,
            symbol="MSFT",
            side=OrderSide.BUY,
            status=BrokerOrderStatus.REJECTED,
            submitted_quantity=1,
        )
    )
    opened = IncidentService(store, auto_diagnose=False).scan()
    assert sorted(i.kind for i in opened) == ["broker_rejection", "broker_rejection"]
    assert {i.details.get("symbol") for i in opened} == {"AAPL", "MSFT"}
    assert store.list_tasks(limit=10) == []  # auto diagnosis off


def test_safety_errors_open_incidents_once_while_open():
    store = InMemoryStore()
    service = IncidentService(store, auto_diagnose=False)
    bad = report(
        issue("position_mismatch"),
        issue("unknown_agent_orders"),
        issue("stale_market_data", SafetySeverity.WARNING),
    )
    opened = service.record_safety(bad)
    assert sorted(i.kind for i in opened) == [
        "reconciliation_mismatch",
        "unknown_agent_order",
    ]
    assert service.record_safety(bad) == []  # a dashboard refresh doesn't open more
    assert len(store.list_incidents()) == 2


def test_diagnosis_cites_evidence_and_passes_the_check():
    store = InMemoryStore()
    add_bars(store)
    task = failed_task(store)
    [incident] = IncidentService(store, auto_diagnose=False).scan()
    agent = TriageAgent(store, triage_model)
    diagnosed = agent.diagnose(incident.id)

    assert diagnosed.status == IncidentStatus.DIAGNOSED
    assert diagnosed.diagnosis["cause_category"] == "stale_or_missing_data"
    assert diagnosed.diagnosis["next_step_action"] == "reingest_bars"
    tools = [e["tool"] for e in diagnosed.evidence]
    assert tools == ["get_incident", "get_task", "get_price_bars"]
    assert (
        task.id in diagnosed.evidence[1]["text"]
        and "2024-06-10" in diagnosed.evidence[2]["text"]
    )
    assert diagnosed.evidence_gate["passed"], diagnosed.evidence_gate["reasons"]
    assert any(
        e["event_type"] == "incident_diagnosed" for e in store.list_audit_events()
    )


def test_a_claim_with_a_figure_not_in_its_evidence_fails_the_check():
    store = InMemoryStore()
    add_bars(store)
    failed_task(store)
    [incident] = IncidentService(store, auto_diagnose=False).scan()
    wrong = {"text": "AAPL closed at 250.75 on 2024-06-10 [E3].", "evidence": ["E3"]}
    diagnosed = TriageAgent(store, lambda: triage_model(claim=wrong)).diagnose(
        incident.id
    )
    assert diagnosed.evidence_gate["passed"] is False
    assert "250.75" in diagnosed.evidence_gate["reasons"][0]


def test_the_agent_tools_only_read():
    store = InMemoryStore()
    add_bars(store)
    failed_task(store)
    tools = {t.name: t for t in build_tools(store)}
    assert "no stored bars" in tools["get_price_bars"].invoke({"symbol": "TSLA"})
    assert "unavailable" in tools["get_safety_report"].invoke({})
    assert "no log file" in tools["get_worker_log"].invoke({})
    assert '"status": "failed"' in tools["get_tasks"].invoke({})
    before = (len(store.list_tasks(limit=100)), len(store.list_audit_events()))
    for name, args in [
        ("get_audit_events", {}),
        ("get_proposals", {}),
        ("get_broker_orders", {}),
        ("get_documents", {"symbol": "AAPL"}),
        ("get_task", {"task_id": "x"}),
    ]:
        tools[name].invoke(args)
    assert (len(store.list_tasks(limit=100)), len(store.list_audit_events())) == before


def test_worker_log_tool_reads_the_tail(tmp_path):
    log = tmp_path / "worker.log"
    log.write_text("start\nERROR broker 401 unauthorized\nidle\n", encoding="utf-8")
    tool = {t.name: t for t in build_tools(InMemoryStore(), log_path=log)}[
        "get_worker_log"
    ]
    assert tool.invoke({"contains": "ERROR"}) == "ERROR broker 401 unauthorized"


def test_worker_diagnoses_a_failed_task_without_being_asked():
    store = InMemoryStore()
    add_bars(store)
    research = make_service(
        store, llms=LLMPair(deep=triage_model(), quick=triage_model())
    )
    worker = build_default_worker(
        store,
        OrderWorkflow(store, RiskEngine(), MockRobinhoodGateway()),
        research=research,
    )

    def broken(task):
        raise ValueError("no bars for AAPL after 2024-06-10")

    worker.register("market_data.quality_check", broken)
    agent = AgentOS(store).register_agent(
        Agent(name="ops", role=AgentRole.DATA_QUALITY)
    )
    AgentOS(store).create_task(
        AgentTask(agent_id=agent.id, kind="market_data.quality_check")
    )
    assert worker.run_once().failed == 1
    [incident] = store.list_incidents()
    assert incident.status == IncidentStatus.OPEN
    assert worker.run_once().succeeded == 1  # the queued triage.diagnose
    incident = store.get_incident(incident.id)
    assert (
        incident.status == IncidentStatus.DIAGNOSED
        and incident.diagnosis["cause_category"]
    )
    assert any(e["event_type"] == TRIAGE_USAGE_EVENT for e in store.list_audit_events())


def test_confirmed_incidents_become_cases_and_replay_from_recorded_results():
    store = InMemoryStore()
    add_bars(store)
    failed_task(store)
    service = IncidentService(store, auto_diagnose=False)
    [incident] = service.scan()
    agent = TriageAgent(store, triage_model)
    agent.diagnose(incident.id)
    with pytest.raises(ValueError, match="category must be one of"):
        service.resolve(incident.id, "gremlins")
    service.resolve(
        incident.id, "stale_or_missing_data", "ingest skipped a holiday", "op"
    )
    [case] = store.list_triage_cases()
    assert (
        case.status.value == "candidate"
        and case.original_category == "stale_or_missing_data"
    )
    with pytest.raises(ValueError, match="no approved triage cases"):
        run_triage_eval(agent)
    review_triage_case(store, case.id, CaseReview(approve=True, reviewed_by="op"))

    # The replay serves recorded results, so changing the live records changes nothing.
    store.save_price_bars(
        [
            PriceBar(
                symbol="AAPL",
                timestamp=datetime(2024, 7, 1, tzinfo=UTC),
                open=1,
                high=1,
                low=1,
                close=1,
            )
        ]
    )
    record = run_triage_eval(agent, label="baseline")
    assert record.suite == "triage" and record.status.value == "completed"
    assert record.metrics["hit_rate"] == 1.0 and record.metrics["failed_count"] == 0
    assert record.metrics["original_hit_rate"] == 1.0

    other = run_triage_eval(
        TriageAgent(store, lambda: triage_model(category="code_bug"))
    )
    assert other.metrics["hit_rate"] == 0.0


def test_recorded_results_fall_back_to_the_same_tool():
    recorded = RecordedResults(
        [
            {"id": "E1", "tool": "get_incident", "args": {}, "text": "incident"},
            {
                "id": "E2",
                "tool": "get_price_bars",
                "args": {"symbol": "AAPL", "limit": 3},
                "text": "bars",
            },
        ]
    )
    assert recorded.serve("get_price_bars", {"symbol": "AAPL", "limit": 3}) == "bars"
    assert recorded.serve("get_price_bars", {"symbol": "AAPL", "limit": 5}).endswith(
        "bars"
    )
    assert "unavailable" in recorded.serve("get_worker_log", {})


def test_incident_routes(tmp_path, monkeypatch):
    import importlib

    from fastapi.testclient import TestClient

    monkeypatch.setenv("TRADING_PLATFORM_DB_PATH", str(tmp_path / "api.db"))
    import trading_platform_api.api.wiring as wiring
    from trading_platform_api.main import app

    importlib.reload(wiring)
    client = TestClient(app)
    created = client.post(
        "/incidents", json={"title": "AAPL proposal stuck", "diagnose": False}
    ).json()
    assert created["kind"] == "on_demand" and created["status"] == "open"
    assert client.get("/incidents").json()["incidents"][0]["id"] == created["id"]
    assert (
        client.post(
            f"/incidents/{created['id']}/resolve", json={"category": "nope"}
        ).status_code
        == 400
    )
    resolved = client.post(
        f"/incidents/{created['id']}/resolve",
        json={"category": "stale_order", "cause": "old order"},
    ).json()
    assert resolved["status"] == "resolved"
    assert (
        client.get("/triage/cases").json()["cases"] == []
    )  # never diagnosed: nothing to replay
    assert client.post("/incidents", json={"title": " "}).status_code == 400
    assert client.get("/research/evals?suite=triage").json() == {"evals": []}


def test_repeats_in_one_scan_share_an_incident_and_resolve_is_final():
    store = InMemoryStore()
    failed_task(store)
    failed_task(store)
    service = IncidentService(store, auto_diagnose=False)
    [incident] = service.scan()
    assert incident.occurrences == 2
    service.resolve(incident.id, "configuration")
    with pytest.raises(ValueError, match="already resolved"):
        service.resolve(incident.id, "code_bug")


def test_a_provider_error_is_kept_on_the_incident():
    store = InMemoryStore()
    failed_task(store)
    [incident] = IncidentService(store, auto_diagnose=False).scan()

    def broken():
        raise RuntimeError("401 invalid api key")

    diagnosed = TriageAgent(store, broken).diagnose(incident.id)
    assert diagnosed.status == IncidentStatus.OPEN
    assert diagnosed.diagnosis_error == "RuntimeError: 401 invalid api key"
