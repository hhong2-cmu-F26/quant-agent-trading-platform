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


def test_transferred_cost_basis_and_bounded_candidates():
    store, *_ = build()
    store.save_position(PortfolioPosition(symbol="X", quantity=10, average_price=200))
    ledger = sleeves.book(store)
    row = ledger.position(r.LONG, "X")
    row.quantity = 10
    row.average_price = 100
    store.save_sleeves(ledger)
    store.save_position(PortfolioPosition(symbol="X", quantity=20, average_price=150))
    sleeves.assign(store, "X", {r.LONG: 20}, 0, "op")
    assert sleeves.book(store).position(r.LONG, "X").average_price == 150
    order = OrderProposalCreate(
        agent_id="a", symbol="X", side="sell", quantity=8, limit_price=10
    )
    assert reviewed._bounded(order, {"X": -4}).quantity == 4
    assert reviewed._bounded(order, {"X": -40}).quantity == 8
    assert reviewed._bounded(order, {"X": 5}) is None
    assert reviewed._bounded(order, {}) is None


def test_sqlite_fill_rollback_and_retry(tmp_path, monkeypatch):
    from trading_platform_api.core.sqlite_store import SQLiteStore
    from trading_platform_api.core.models import BrokerOrderSnapshot
    from trading_platform_api.trading.reconciliation import ReconciliationService
    from test_reconciliation import build_submitted_buy

    store = SQLiteStore(tmp_path / "rollback.db")
    p = build_submitted_buy(store)
    snapshot = BrokerOrderSnapshot(
        broker_order_id=p.execution.broker_order_id,
        proposal_id=p.id,
        symbol=p.symbol,
        side=p.side,
        status="filled",
        submitted_quantity=10,
        filled_quantity=10,
        average_fill_price=100,
    )
    write = store._write_object

    def fail(conn, kind, key, model):
        if kind == "broker_order":
            raise OSError("interrupted")
        write(conn, kind, key, model)

    service = ReconciliationService(store)
    with monkeypatch.context() as patch:
        patch.setattr(store, "_write_object", fail)
        with pytest.raises(OSError, match="interrupted"):
            service.reconcile_order(snapshot)
    assert not store.get_position(p.symbol) and not store.sleeve_book()
    service.reconcile_order(snapshot)
    service.reconcile_order(snapshot)
    assert (
        store.get_position(p.symbol).quantity
        == sleeves.book(store).total(p.symbol)
        == 10
    )


def test_shadow_review_is_frozen_and_candidate_only(monkeypatch):
    monkeypatch.delenv("TRADING_PLATFORM_MANDATE_PATH", raising=False)
    store = rotating_store()
    store.save_account_state(AccountState(equity=100000, cash=100000))
    calls = []

    def analyze(symbol, day, options):
        calls.append(symbol)
        return ResearchRun(
            symbol=symbol,
            trade_date=day,
            agent_id=options.agent_id,
            status="completed",
            rating="Buy",
        )

    pipeline = SimpleNamespace(
        workflow=SimpleNamespace(store=store), research=SimpleNamespace(analyze=analyze)
    )
    entries = r.registry(store).entries

    def batch():
        return list(reviewed.candidates(pipeline, entries, date(2024, 1, 2), "agent"))

    first = batch()
    assert first and len(first) == 2 * len(calls)
    assert [i.order for i in first if i.spec.strategy_id == r.RANKED] == [
        i.order for i in first if i.spec.strategy_id == r.COMBINED
    ]
    assert len(batch()) == 2 * len(calls)
    assert not store.list_proposals()


def test_external_addition_requires_verified_basis():
    store, *_ = build()
    store.save_position(PortfolioPosition(symbol="X", quantity=10, average_price=300))
    sleeves.baseline(store)
    store.save_position(
        PortfolioPosition(symbol="X", quantity=15, average_price=2500 / 15)
    )
    allocation = {"manual": 10, r.LONG: 5}
    with pytest.raises(ValueError, match="acquisition_price"):
        sleeves.assign(store, "X", allocation, 0, "op")
    sleeves.assign(store, "X", allocation, 0, "op", acquisition_price=100)
    assert sleeves.book(store).position(r.LONG, "X").average_price == 100
    assert sleeves.remaining(0.1 + 0.2, 0.3) == 0
