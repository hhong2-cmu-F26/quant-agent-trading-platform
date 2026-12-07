import pytest

from test_research_bridge_service import setup as bridge_setup
from test_research_graph import TOOLS, scripted_pair
from test_research_parameters import attach_eval
from test_research_service import make_service
from trading_platform_api.research.service import RunOptions
from trading_platform_api.research.graph.build import GraphHooks
from trading_platform_api.core.models import StrategyParameterChange
from trading_platform_api.strategies.parameter_governance import (
    ParameterGovernanceService,
)
from trading_platform_api.research.tools.evidence import (
    EvidenceLedger,
    GateConfig,
    check_claims,
    claim_numbers,
    with_evidence,
)
from trading_platform_api.research.graph.build import (
    build_research_graph,
    initial_state,
)

FUNDAMENTALS = (
    "Revenue (TTM): 1,234,000,000\nProfit Margin: 0.2531\nPE Ratio (TTM): 31.42\n"
    "Reported 2025-01-30"
)
BARS = "Date,Open,Close\n2025-01-02,240.10,243.85\n2025-01-03,243.90,100"


def ledger():
    evidence = EvidenceLedger()
    evidence.add("get_fundamentals", {"ticker": "AAPL"}, FUNDAMENTALS)
    evidence.add("get_stock_data", {"start_date": "2025-01-01"}, BARS)
    return evidence


def check(*claims, **config):
    return check_claims(
        [{"text": t, "evidence": e} for t, e in claims], ledger(), GateConfig(**config)
    )


@pytest.mark.parametrize(
    "text,evidence",
    [
        ("Revenue reached $1.2B", ["E1"]),  # scaled and rounded
        ("Margin was 25.3%", ["E1"]),  # a fraction stated as a percentage
        ("PE of 31.4 as reported on 2025-01-30", ["E1"]),
        ("Closed at 243.85 on 2025-01-02", ["E2"]),  # a CSV row with a date in front
        ("Closed at 100 on 2025-01-03 [E2]", []),  # an id cited inline counts
        ("Up two days, over 3 sessions", ["E2"]),  # small counts are not checked
    ],
)
def test_supported_claims_pass(text, evidence):
    result = check((text, evidence))
    assert result["passed"], result["reasons"]
    assert result["claims"][0]["ok"]


@pytest.mark.parametrize(
    "text,evidence,unmatched",
    [
        ("Closed at 250.00", ["E2"], ["250.00"]),
        ("Revenue reached $2.5B", ["E1"], ["$2.5B"]),
        (
            "PE of 31.42",
            ["E2"],
            ["31.42"],
        ),  # the figure exists, but not in the cited evidence
        ("Closed at 243.85 on 2025-02-02", ["E2"], ["2025-02-02"]),
        ("Revenue reached $1.2B", ["E9"], ["$1.2B"]),  # an id the run never produced
    ],
)
def test_unsupported_figures_fail(text, evidence, unmatched):
    result = check((text, evidence))
    assert not result["passed"]
    assert result["claims"][0]["unmatched_numbers"] == unmatched


def test_too_few_cited_claims_or_none_fail():
    assert check()["reasons"] == ["the decision makes no claims"]
    result = check(("Brand is strong", []), ("Margin was 25.3%", ["E1"]))
    assert not result["passed"] and result["cited_share"] == 0.5
    assert "only 50% of claims cite valid evidence" in result["reasons"][0]
    assert check(
        ("Brand is strong", []), ("Margin was 25.3%", ["E1"]), min_cited_share=0.5
    )["passed"]


def test_a_disabled_gate_records_but_does_not_hold():
    result = check(("Closed at 250.00", ["E2"]), enabled=False)
    assert result["passed"] and not result["enforced"] and result["reasons"]


def test_ids_and_dates_are_not_read_as_figures():
    assert claim_numbers("Revenue [E12] on 2025-01-30 rose 4 points") == []


def test_timestamps_are_not_read_as_figures():
    from trading_platform_api.research.tools.evidence import evidence_values

    # 04:09 once matched "900%" as the fraction 9.0, failing a test by the clock
    assert evidence_values('"created_at": "2026-12-07T04:09:51.900123+00:00"') == []
    assert evidence_values("checked at 09:30Z, close 12.5") == [12.5]
    assert claim_numbers("At 09:45 on 2026-12-07T09:45:00 it rose 12.5%") == [
        ("12.5%", claim_numbers("12.5%")[0][1])
    ]


def test_ledger_survives_a_resume(tmp_path):
    path = tmp_path / "evidence.jsonl"
    first = EvidenceLedger(path)
    assert first.add("get_news", {"ticker": "AAPL"}, "a") == "E1"
    resumed = EvidenceLedger(path)
    assert resumed.add("get_news", {"ticker": "AAPL"}, "b") == "E2"
    assert [i.text for i in resumed.items()] == ["a", "b"]
    resumed.clear_file()
    assert not path.exists()


def test_wrapped_tools_label_and_record_their_results():
    evidence = EvidenceLedger()
    tool = with_evidence(TOOLS["market"], evidence)[0]
    output = tool.invoke({"curr_date": "2025-01-02"})
    assert output.startswith("[E1] get_stock_data result (cite it as [E1]):")
    assert evidence.items()[0].args == {"curr_date": "2025-01-02"}


def test_graph_records_evidence_and_shows_the_index_to_the_portfolio_manager():
    llms = scripted_pair()
    evidence = EvidenceLedger()
    graph = build_research_graph(llms, TOOLS, hooks=GraphHooks(evidence=evidence))
    final = graph.invoke(initial_state("AAPL", "2025-01-02"), {"recursion_limit": 100})

    tools = sorted(item.tool for item in evidence.items())
    assert tools == [
        "get_fundamentals",
        "get_news",
        "get_news",
        "get_reddit",
        "get_stock_data",
        "get_stocktwits",
    ]
    pm_prompt = next(
        c["prompt"] for c in llms.deep.calls if c.get("schema") == "PortfolioDecision"
    )
    assert "**Evidence**" in pm_prompt and "get_stock_data(" in pm_prompt
    assert final["portfolio_decision"]["claims"][0]["evidence"] == ["E1"]
    analyst_prompts = [c["prompt"] for c in llms.quick.calls if c["kind"] == "chat"]
    assert any("cite the id it came from" in p for p in analyst_prompts)


def with_claims(llms, claims):
    original = llms.deep.structured_responder

    def structured(schema, prompt):
        result = original(schema, prompt)
        return (
            {**result, "claims": claims}
            if schema.__name__ == "PortfolioDecision"
            else result
        )

    llms.deep.structured_responder = structured
    return llms


def test_research_run_records_the_gate_and_the_bridge_holds_a_failed_decision():
    store, agent, _, _, bridge = bridge_setup()
    llms = with_claims(
        scripted_pair(),
        [{"text": "Market data shows a close of 999.99.", "evidence": ["E1"]}],
    )
    service = make_service(store, llms)
    run = service.analyze("AAPL", "2025-01-02", RunOptions(agent_id=agent.id))

    assert run.evidence and run.evidence[0]["id"] == "E1"
    assert not run.evidence_gate["passed"]
    assert run.evidence_gate["claims"][0]["unmatched_numbers"] == ["999.99"]
    event = [
        e
        for e in store.list_audit_events()
        if e["event_type"] == "research_evidence_checked"
    ][-1]
    assert event["payload"]["passed"] is False

    result = bridge.propose(run.id)
    assert (
        result["action"] == "none"
        and "evidence gate held the decision" in result["reason"]
    )
    assert result["proposal_id"] is None


def test_a_supported_decision_goes_on_to_a_proposal():
    store, agent, _, _, bridge = bridge_setup()
    service = make_service(store, scripted_pair())
    run = service.analyze("AAPL", "2025-01-02", RunOptions(agent_id=agent.id))
    assert run.evidence_gate["passed"], run.evidence_gate["reasons"]
    assert bridge.propose(run.id)["action"] == "buy"


def test_the_minimum_cited_share_goes_through_parameter_approval():
    store, agent, _, _, _ = bridge_setup()
    governance = ParameterGovernanceService(store)
    with pytest.raises(ValueError):
        governance.propose(
            StrategyParameterChange(
                strategy_id="llm_multi_agent_v1",
                proposed_parameters={"evidence_min_cited_share": 1.5},
            )
        )
    change = governance.propose(
        StrategyParameterChange(
            strategy_id="llm_multi_agent_v1",
            proposed_parameters={"evidence_min_cited_share": 0.4},
        )
    )
    attach_eval(store, change)
    governance.approve(change.id)

    llms = with_claims(
        scripted_pair(),
        [
            {"text": "Trend is up.", "evidence": ["E1"]},
            {"text": "Brand is strong.", "evidence": []},
        ],
    )
    run = make_service(store, llms).analyze(
        "AAPL", "2025-01-02", RunOptions(agent_id=agent.id)
    )
    assert run.evidence_gate["min_cited_share"] == 0.4 and run.evidence_gate["passed"]


def test_runs_made_before_the_gate_are_not_held():
    store, _, run, _, bridge = bridge_setup()
    assert run.evidence_gate is None
    assert bridge.propose(run.id)["action"] == "buy"


def test_report_shows_the_check_and_the_evidence():
    from trading_platform_api.research.memory.reporting import render_report

    store, agent, _, _, _ = bridge_setup()
    llms = with_claims(
        scripted_pair(),
        [{"text": "Market data shows a close of 999.99.", "evidence": ["E1"]}],
    )
    report = render_report(
        make_service(store, llms).analyze(
            "AAPL", "2025-01-02", RunOptions(agent_id=agent.id)
        )
    )
    assert "### Evidence Check" in report and "held the decision (REVIEW)" in report
    assert (
        "[NOT SUPPORTED] Market data shows a close of 999.99. (E1; not in evidence: 999.99)"
        in report
    )
    assert "] get_stock_data\n" in report and "#### [E1] " in report


def test_runs_list_leaves_out_evidence_text(tmp_path, monkeypatch):
    import importlib

    from fastapi.testclient import TestClient

    from trading_platform_api.core.models import ResearchRun

    monkeypatch.setenv("TRADING_PLATFORM_DB_PATH", str(tmp_path / "api.db"))
    import trading_platform_api.api.wiring as wiring
    from trading_platform_api.main import app

    wiring = importlib.reload(wiring)
    run = wiring.repository.save_research_run(
        ResearchRun(
            symbol="AAPL",
            trade_date="2025-01-02",
            evidence=[
                {
                    "id": "E1",
                    "tool": "get_news",
                    "args": {"ticker": "AAPL"},
                    "text": "long text",
                }
            ],
        )
    )
    client = TestClient(app)
    listed = client.get("/research/runs").json()["runs"][0]
    assert listed["evidence"] == [
        {"id": "E1", "tool": "get_news", "args": {"ticker": "AAPL"}}
    ]
    assert (
        client.get(f"/research/runs/{run.id}").json()["evidence"][0]["text"]
        == "long text"
    )
