from datetime import date
from types import SimpleNamespace
import pytest

from trading_platform_api.core.models import (
    AccountState,
    PortfolioPosition,
    OrderProposalCreate,
    OrderProposal,
    ResearchRun,
    LoopReport,
)
from trading_platform_api.strategies import registry as r, sleeves, reviewed
from trading_platform_api.strategies.batch import process, Intent, due
from trading_platform_api.strategies.outcomes import breakdown
from trading_platform_api.strategies.universe import RankedConfig
from trading_platform_api.strategies.parameter_governance import (
    ParameterGovernanceService,
)
from test_research_pipeline import build
from test_phase_q import rotating_store


def test_registry_versions_and_approval():
    store, wf, *_ = build()
    state = r.registry(store)
    assert state.entries[r.RANKED].mode == "shadow"
    assert not due(state.entries[r.COMBINED], date(2024, 1, 3))
    assert due(state.entries[r.COMBINED], date(2024, 1, 2))
    over = r.request_change(wf, r.LONG, r.Change(budget=r.Budget(fraction=0.6)), "a")
    with pytest.raises(ValueError, match="equity"):
        r.approve(wf, over.id, "b")
    r.request_change(wf, r.LLM, r.Change(budget=r.Budget(fraction=0.4)), "a")
    with pytest.raises(ValueError, match="authenticated"):
        ParameterGovernanceService(store).approve(over.id)
    assert r.approve(wf, over.id, "b").budget.fraction == 0.6
    with pytest.raises(ValueError, match="stale"):
        r.request_change(wf, r.LONG, r.Change(version=0, mode="off"), "a")
    r.request_change(wf, r.LONG, r.Change(mode="off"), "a")
    draft = r.request_change(wf, r.LONG, r.Change(mode="paper"), "a")
    with pytest.raises(ValueError, match="proven"):
        r.approve(wf, draft.id, "b")
    assert r.registry(store).entries[r.LONG].mode == "off"


def test_manual_ownership_and_budget():
    store, wf, *_, agent = build()
    store.save_position(PortfolioPosition(symbol="X", quantity=10, average_price=100))
    store.save_account_state(AccountState(equity=2000))
    sell = OrderProposal(
        order_type="limit",
        symbol="X",
        agent_id=agent.id,
        quantity=6,
        side="sell",
        strategy_id=r.LLM,
        limit_price=100,
    )
    with pytest.raises(ValueError, match="sleeve"):
        sleeves.guard(wf.mandate, sell)
    sleeves.assign(store, "X", {r.LLM: 6, "manual": 4}, 0, "op")
    sleeves.guard(wf.mandate, sell)
    with pytest.raises(ValueError, match="stale"):
        sleeves.assign(store, "X", {r.LONG: 10}, 0, "op")
    with pytest.raises(ValueError, match="capital"):
        sleeves.guard(wf.mandate, sell.model_copy(update={"side": "buy"}))
    store.save_position(PortfolioPosition(symbol="X", quantity=9, average_price=100))
    with pytest.raises(ValueError, match="position_mismatch"):
        sleeves.guard(wf.mandate, sell)


def test_deterministic_batch_and_crosses():
    store, wf, *_, agent = build()
    store.save_account_state(AccountState(equity=5000, cash=5000, buying_power=5000))
    entries = r.registry(store).entries
    pipeline = SimpleNamespace(
        store=store, workflow=wf, _review=lambda pid: {"stopped_at": "policy"}
    )

    def item(sid, side):
        return Intent(
            entries[sid],
            OrderProposalCreate(
                agent_id=agent.id,
                symbol="X",
                side=side,
                quantity=8,
                limit_price=100,
                strategy_id=sid,
            ),
        )

    entries[r.RANKED].mode = "paper"
    entries[r.RANKED].priority = 15
    store.save_registry(r.Registry(entries=entries))
    a = item(r.RANKED, "buy")
    a.order.strategy_id = None
    b = item(r.LONG, "buy")
    outcome = process(pipeline, [b, a], "2024-01-02")
    assert outcome[0]["strategy_id"] == r.RANKED
    assert "account symbol cap" in outcome[1]["error"]
    sell = item(r.LONG, "sell")
    a.order.rationale = "next"
    outcome = process(pipeline, [a, sell], "2024-02-01")
    assert outcome[0]["action"] == "sell"
    assert store.get_proposal(outcome[0]["proposal_id"]).cross_strategies == [r.RANKED]


def test_evidence_and_shadow_outcome():
    store = rotating_store()
    spec = r.registry(store).entries[r.COMBINED]
    run = ResearchRun(
        symbol="Q1", trade_date="2024-01-02", rating="Sell", status="completed"
    )
    assert not reviewed.verdict(run, "buy")[0]
    run.evidence_gate = {
        "passed": True,
        "claims": [{"ok": True, "valid_evidence": ["E1"]}],
    }
    assert reviewed.verdict(run, "buy")[0]
    assert not reviewed.verdict(run, "sell")[0]
    intent = reviewed._candidate(spec, ("Q1", 5, 50), "a", run.trade_date)
    intent.veto = True
    process(
        SimpleNamespace(store=store, workflow=SimpleNamespace(store=store)),
        [intent],
        run.trade_date,
    )
    breakdown(store, date(2024, 1, 12), [], store.list_observations())
    result = store.list_observations()[0].follow_up
    assert result["avoided_pct"] + result["foregone_pct"] == abs(result["return_pct"])
    assert not store.list_proposals()


def test_paired_requires_matching_frozen_decisions(monkeypatch):
    monkeypatch.delenv("TRADING_PLATFORM_MANDATE_PATH", raising=False)
    store = rotating_store()
    cfg = RankedConfig(start=date(2024, 1, 2), end=date(2024, 12, 31))
    partial = reviewed.paired(store, cfg)
    assert partial.result["missing_reviews"] and not partial.validation["paired_proven"]
    for row in partial.result["source"]:
        store.save_loop_report(
            "candidate_reviews",
            LoopReport(
                day=date.fromisoformat(row["date"]),
                data={
                    s: dict(quantity=q, price=p, veto=False)
                    for s, q, p in row["orders"]
                },
            ),
        )
    equal = reviewed.paired(store, cfg)
    assert not equal.result["missing_reviews"]
    assert equal.metrics["return_pct"] == equal.metrics["benchmarks"][r.RANKED]
    assert not equal.validation["paired_proven"]
