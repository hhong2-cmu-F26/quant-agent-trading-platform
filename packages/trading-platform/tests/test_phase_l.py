"""Phase L: the drill report, the live reply checks and the live-model figures."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta

from langchain_core.messages import AIMessage

from trading_platform_api.broker.gateway import RobinhoodMCPGateway
from trading_platform_api.ops.drill import judge_days
from trading_platform_api.ops.live_model import report as model_report
from trading_platform_api.core.models import (
    DeskQuestion,
    OrderProposal,
    OrderSide,
    OrderType,
    ProposalStatus,
    ResearchRun,
    ResearchRunStatus,
)
from trading_platform_api.assistants.readonly_agent import (
    AgentBrief,
    AgentLimits,
    ReadonlyAgent,
)
from trading_platform_api.broker.mcp.reply_check import (
    CHECKS,
    EVENT,
    ReplyJournal,
    check_advanced_orders,
    check_place_equity_order,
    check_pnl_trade_history,
    check_trade_approvals,
    report as reply_report,
)
from trading_platform_api.research.llm.budget import RunGuard
from trading_platform_api.research.tools.evidence import EvidenceLedger, GateConfig
from trading_platform_api.research.llm.scripted import ScriptedChatModel
from trading_platform_api.core.store import InMemoryStore
from builders import with_defaults


# -- reply checks ---------------------------------------------------------------------


def test_reply_checks_name_the_fields_the_parser_needs():
    assert check_place_equity_order({"order": {"id": "o1", "state": "queued"}}) == []
    assert (
        check_place_equity_order(
            {"customer_approval_required": True, "order": {"id": "o1"}}
        )
        == []
    )
    problems = check_place_equity_order({"ok": True})
    assert len(problems) == 2 and "ref id" in problems[0]

    assert (
        check_trade_approvals(
            {"approvals": [{"approval_id": "a", "state": "pending", "expires_at": "x"}]}
        )
        == []
    )
    assert any(
        "expires_at" in p for p in check_trade_approvals({"approvals": [{"id": "a"}]})
    )
    assert check_trade_approvals({}) == ["no 'approvals' list in the reply"]

    group = {
        "id": "g",
        "ref_id": "r",
        "state": "active",
        "advanced_order_links": [
            {"order": {"state": "queued", "trigger": "stop"}},
            {"order": {"state": "queued", "type": "limit"}},
        ],
    }
    assert check_advanced_orders({"advanced_orders": [group]}) == []
    assert any(
        "1 legs" in p
        for p in check_advanced_orders(
            {
                "advanced_orders": [
                    {**group, "advanced_order_links": group["advanced_order_links"][:1]}
                ]
            }
        )
    )
    assert (
        check_pnl_trade_history(
            {
                "trades": [
                    {
                        "symbol": "AAPL",
                        "closed_at": "2025-03-03T15:00:00Z",
                        "realized_pnl": "12.5",
                    }
                ]
            }
        )
        == []
    )
    assert len(check_pnl_trade_history({"trades": [{"symbol": "AAPL"}]})) == 2


def test_journal_records_each_shape_once_and_every_problem():
    store = InMemoryStore()
    journal = ReplyJournal(store)
    good = {"order": {"id": "o1", "state": "queued"}}
    journal("place_equity_order", good)
    journal(
        "place_equity_order", {"order": {"id": "o2", "state": "filled"}}
    )  # same shape
    journal("place_equity_order", {"ok": True})
    journal("place_equity_order", {"ok": True})  # problems are recorded each time
    journal("get_trade_approvals", {"approvals": []})  # empty: nothing to learn
    journal("get_equity_quotes", {"quotes": []})  # not checked
    events = [e for e in store.list_audit_events() if e["event_type"] == EVENT]
    assert len(events) == 3
    assert events[0]["payload"]["problems"] == []

    result = reply_report(store)
    assert result["tools"]["place_equity_order"]["replies"] == 3
    assert result["with_problems"] == ["place_equity_order"]
    assert "get_trade_approvals" in result["unseen"] and not result["verified"]


def test_report_is_verified_once_every_tool_has_a_clean_reply():
    store = InMemoryStore()
    journal = ReplyJournal(store)
    replies = {
        "place_equity_order": {"order": {"id": "o", "state": "queued"}},
        "place_advanced_order": {"advanced_order": {"id": "g", "state": "active"}},
        "cancel_equity_order": {"id": "o", "state": "cancelled"},
        "get_trade_approvals": {
            "approvals": [{"id": "a", "state": "pending", "expires_at": "t"}]
        },
        "get_advanced_orders": {
            "advanced_orders": [
                {
                    "id": "g",
                    "ref_id": "r",
                    "state": "active",
                    "advanced_order_links": [
                        {"order": {"state": "queued", "trigger": "stop"}},
                        {"order": {"state": "queued", "type": "limit"}},
                    ],
                }
            ]
        },
        "get_pnl_trade_history": {
            "trades": [{"symbol": "A", "closed_at": "2025-03-03", "realized_gain": 1}]
        },
    }
    assert set(replies) == set(CHECKS)
    for tool, data in replies.items():
        journal(tool, data)
    assert reply_report(store)["verified"] is True


def test_the_gateway_hands_every_reply_to_its_journal():
    class Transport:
        async def call_tool(self, name, args):
            return {"data": {"order": {"id": "o1", "state": "queued"}}}

    seen = []
    gateway = RobinhoodMCPGateway(Transport(), account_number="A1")
    gateway.reply_journal = lambda tool, data: seen.append((tool, data))
    asyncio.run(gateway._call("place_equity_order", {}))
    assert seen == [("place_equity_order", {"order": {"id": "o1", "state": "queued"}})]

    def broken(tool, data):
        raise RuntimeError("journal failed")

    # the real journal swallows its own errors; a broken store must not break the call
    class BrokenStore(InMemoryStore):
        def audit(self, *args, **kwargs):
            raise RuntimeError("disk full")

    gateway.reply_journal = ReplyJournal(BrokenStore())
    assert asyncio.run(gateway._call("place_equity_order", {}))["order"]["id"] == "o1"


# -- drill ----------------------------------------------------------------------------


def at(day: int, hour: int) -> datetime:
    """A UTC time on March ``day`` 2025; 14:00 UTC is 10:00 in New York."""
    return datetime(2025, 3, day, hour, tzinfo=UTC)


def event(store, event_type, when, **payload):
    store.audit_events.append(
        {"event_type": event_type, "payload": payload, "created_at": when.isoformat()}
    )


def cycle(store, day, **fields):
    f = with_defaults({"safety": True, "proposals": (), "aborted": False}, fields)
    safety, proposals, aborted = f.safety, f.proposals, f.aborted
    trade_date = f"2025-03-{day:02d}"
    event(store, "pipeline_cycle_started", at(day, 13), trade_date=trade_date)
    if aborted:
        event(
            store,
            "pipeline_cycle_aborted",
            at(day, 13),
            trade_date=trade_date,
            reason="live safety check failed",
            issues=["stale_data"],
        )
        return
    event(
        store,
        "pipeline_cycle_completed",
        at(day, 14),
        trade_date=trade_date,
        safety_passed=safety,
        safety_issues=[] if safety else ["position_mismatch"],
        proposals=list(proposals),
    )


def run(store, day, **fields):
    f = with_defaults(
        {"status": ResearchRunStatus.COMPLETED, "error": None, "audited": True}, fields
    )
    status, error, audited = f.status, f.error, f.audited
    record = ResearchRun(
        symbol="AAPL",
        trade_date=f"2025-03-{day:02d}",
        status=status,
        error=error,
        usage={"total_tokens": 1000},
        created_at=at(day, 13),
    )
    store.save_research_run(record)
    if audited:
        event(store, "research_run_started", at(day, 13), research_run_id=record.id)
        finished = (
            "research_run_failed"
            if status == ResearchRunStatus.FAILED
            else "research_run_completed"
        )
        event(store, finished, at(day, 13), research_run_id=record.id)
    return record


def proposal(store, day, status, updated_day):
    p = OrderProposal(
        agent_id="a",
        symbol="AAPL",
        side=OrderSide.BUY,
        quantity=1,
        order_type=OrderType.LIMIT,
        limit_price=100,
        rationale="r",
        status=status,
        created_at=at(day, 13),
        updated_at=at(updated_day, 15),
    )
    store.save_proposal(p)
    event(store, "research_bridge_planned", at(day, 13), proposal_id=p.id)
    return p


def test_drill_days_are_judged_against_the_runbook():
    store = InMemoryStore()
    # Mon 3rd: clean. Tue 4th: aborted. Wed 5th: budget failure.
    # Thu 6th: order filled before Fri's cycle. Fri 7th: no cycle. Mon 10th: today, order open.
    cycle(store, 3)
    run(store, 3)
    cycle(store, 4, aborted=True)
    cycle(store, 5)
    run(
        store,
        5,
        status=ResearchRunStatus.FAILED,
        error="BudgetExceeded: daily token budget",
    )
    filled = proposal(store, 6, ProposalStatus.FILLED, 6)
    cycle(store, 6, proposals=[filled.id])
    event(store, "order_submitted", at(6, 15), proposal_id=filled.id)
    open_order = proposal(store, 10, ProposalStatus.SUBMITTED, 10)
    cycle(store, 10, proposals=[open_order.id])
    event(store, "order_submitted", at(10, 15), proposal_id=open_order.id)

    report = judge_days(store, now=at(10, 20))
    verdicts = {d["date"]: d["verdict"] for d in report["days"]}
    assert verdicts == {
        "2025-03-03": "pass",
        "2025-03-04": "fail",
        "2025-03-05": "fail",
        "2025-03-06": "pass",
        "2025-03-07": "fail",
        "2025-03-10": "pending",
    }
    days = {d["date"]: d for d in report["days"]}
    assert "stale_data" in days["2025-03-04"]["failures"][0]
    assert "budget or time limit" in days["2025-03-05"]["failures"][0]
    assert days["2025-03-07"]["failures"] == ["no pipeline cycle ran"]
    assert days["2025-03-03"]["tokens"] == 1000
    assert report["streak"] == 0 and report["passed"] is False

    # the next cycle starts with the order still open: the 10th fails
    cycle(store, 11)
    later = {d["date"]: d for d in judge_days(store, now=at(11, 20))["days"]}
    assert later["2025-03-10"]["verdict"] == "fail"
    assert "not filled or cancelled" in later["2025-03-10"]["failures"][0]


def test_drill_flags_missing_audit_events_and_safety_errors():
    store = InMemoryStore()
    cycle(store, 3, safety=False)
    event(store, "pipeline_cycle_started", at(4, 13), trade_date="2025-03-04")
    run(store, 4, audited=False)
    ghost = proposal(store, 4, ProposalStatus.APPROVED_FOR_EXECUTION, 4)
    store.audit_events = [
        e for e in store.audit_events if e["event_type"] != "research_bridge_planned"
    ]
    event(
        store,
        "pipeline_cycle_completed",
        at(4, 14),
        trade_date="2025-03-04",
        safety_passed=True,
        proposals=[ghost.id],
    )
    days = {d["date"]: d for d in judge_days(store, now=at(4, 20))["days"]}
    assert "position_mismatch" in days["2025-03-03"]["failures"][0]
    failures = " ".join(days["2025-03-04"]["failures"])
    assert "audit events" in failures and "research_bridge_planned" in failures


def test_streak_counts_ten_trading_days_and_restarts_on_a_parameter_change():
    store = InMemoryStore()
    trading = [3, 4, 5, 6, 7, 10, 11, 12, 13, 14, 17]
    for day in trading:
        cycle(store, day)
    report = judge_days(store, now=at(17, 20))
    assert report["streak"] == 11 and report["passed"] is True

    event(store, "parameter_change_approved", at(12, 21), change_id="c")
    report = judge_days(store, now=at(17, 20))
    assert report["streak_start"] == "2025-03-13" and report["streak"] == 3
    assert report["passed"] is False
    assert judge_days(store, since=date(2025, 3, 14), now=at(17, 20))["streak"] == 2


def test_no_cycles_means_no_days():
    report = judge_days(InMemoryStore(), now=at(3, 20))
    assert report["days"] == [] and report["streak"] == 0


# -- live model -----------------------------------------------------------------------


def test_round_cap_is_reported_when_the_model_still_wants_tools():
    def responder(messages, tools):
        return AIMessage(
            content="",
            tool_calls=[{"name": "lookup", "args": {}, "id": f"c{len(messages)}"}],
        )

    from langchain_core.tools import tool

    @tool
    def lookup() -> str:
        """Look something up."""
        return "nothing"

    from pydantic import BaseModel

    class Answer(BaseModel):
        text: str

    model = ScriptedChatModel(
        responder=responder, structured_responder=lambda schema, prompt: {"text": "x"}
    )

    class Agent(ReadonlyAgent):
        brief = AgentBrief("Test", "s", "answer", Answer)

    agent = Agent(
        InMemoryStore(),
        lambda: model,
        AgentLimits(gate_config=GateConfig(), max_tool_rounds=2),
    )
    result = agent.converse("o", [lookup], EvidenceLedger(), RunGuard())
    assert result["tool_rounds"] == {"used": 2, "cap": 2, "hit_cap": True}


def test_model_checks_leave_out_scripted_eval_and_backtest_runs():
    store = InMemoryStore()

    def research(provider, passed, share, agent_id=None):
        store.save_research_run(
            ResearchRun(
                symbol="AAPL",
                trade_date="2025-03-03",
                status=ResearchRunStatus.COMPLETED,
                provider=provider,
                agent_id=agent_id,
                evidence_gate={
                    "passed": passed,
                    "cited_share": share,
                    "reasons": []
                    if passed
                    else ["only 50% of claims cite valid evidence (minimum 80%)"],
                },
            )
        )

    research("anthropic", True, 1.0)
    research("anthropic", False, 0.5)
    research("scripted", True, 1.0)
    research("anthropic", True, 1.0, agent_id="eval:x")
    research("anthropic", True, 1.0, agent_id="backtest:x")
    store.save_desk_question(
        DeskQuestion(
            question="q",
            evidence_gate={"passed": True},
            usage={
                "total_tokens": 10,
                "tool_rounds": {"used": 6, "cap": 6, "hit_cap": True},
            },
        )
    )
    store.save_desk_question(
        DeskQuestion(question="scripted", usage={"total_tokens": 0})
    )

    result = model_report(store)
    assert result["research"]["runs"] == 2
    assert result["research"]["pass_rate"] == 0.5
    assert result["research"]["below_min_cited_share"] == 1
    assert result["research"]["top_hold_reasons"] == [
        ("only 50% of claims cite valid evidence", 1)
    ]
    assert (
        result["desk"]["answered"] == 1 and result["desk"]["hit_round_cap_rate"] == 1.0
    )
    assert result["triage"]["answered"] == 0


def test_live_routes(tmp_path, monkeypatch):
    import importlib

    from fastapi.testclient import TestClient

    monkeypatch.setenv("TRADING_PLATFORM_DB_PATH", str(tmp_path / "api.db"))
    import trading_platform_api.api.wiring as wiring
    from trading_platform_api.main import app

    importlib.reload(wiring)
    client = TestClient(app)
    assert client.get("/live/drill").json()["streak"] == 0
    assert client.get("/live/drill?since=soon").status_code == 400
    assert client.get("/live/replies").json()["verified"] is False
    assert (
        client.get("/live/model-checks?since=2025-03-01").json()["research"]["runs"]
        == 0
    )


# -- review fixes ---------------------------------------------------------------------


def test_order_close_time_comes_from_the_audit_log_not_updated_at():
    store = InMemoryStore()
    # filled Monday, but its exit order was synced during Tuesday's cycle
    filled = proposal(store, 3, ProposalStatus.FILLED, 4)
    cycle(store, 3, proposals=[filled.id])
    event(store, "order_submitted", at(3, 15), proposal_id=filled.id)
    event(
        store,
        "order_reconciled",
        at(3, 20),
        proposal_id=filled.id,
        broker_status="filled",
    )
    # rejected by the broker Monday: closed, but listed for review
    rejected = proposal(store, 3, ProposalStatus.FAILED, 3)
    event(store, "order_submitted", at(3, 16), proposal_id=rejected.id)
    event(
        store,
        "order_reconciled",
        at(3, 17),
        proposal_id=rejected.id,
        broker_status="failed",
    )
    cycle(store, 4)
    days = {d["date"]: d for d in judge_days(store, now=at(4, 20))["days"]}
    assert days["2025-03-03"]["verdict"] == "pass", days["2025-03-03"]
    assert any("rejected by the broker" in r for r in days["2025-03-03"]["review"])


def test_a_cycle_without_a_safety_result_does_not_pass():
    store = InMemoryStore()
    event(store, "pipeline_cycle_started", at(3, 13), trade_date="2025-03-03")
    event(store, "pipeline_cycle_completed", at(3, 14), trade_date="2025-03-03")
    (day,) = judge_days(store, now=at(3, 20))["days"]
    assert day["verdict"] == "fail" and "no safety result" in day["failures"][0]


def test_symbols_without_a_saved_run_are_listed():
    store = InMemoryStore()
    event(store, "pipeline_cycle_started", at(3, 13), trade_date="2025-03-03")
    run(store, 3)
    event(
        store,
        "pipeline_cycle_completed",
        at(3, 14),
        trade_date="2025-03-03",
        safety_passed=True,
        ratings={"AAPL": "Buy", "MSFT": None},
        proposals=[],
    )
    (day,) = judge_days(store, now=at(3, 20))["days"]
    assert any("MSFT" in r and "AAPL" not in r for r in day["review"])


def test_journal_keeps_shapes_not_values_and_report_can_start_later():
    store = InMemoryStore()
    ReplyJournal(store)("place_equity_order", {"account_number": "5QR123", "ok": True})
    (recorded,) = [e for e in store.list_audit_events() if e["event_type"] == EVENT]
    assert "5QR123" not in str(recorded)
    assert reply_report(store)["with_problems"] == ["place_equity_order"]
    later = datetime.now(UTC) + timedelta(days=1)
    assert reply_report(store, since=later)["with_problems"] == []
