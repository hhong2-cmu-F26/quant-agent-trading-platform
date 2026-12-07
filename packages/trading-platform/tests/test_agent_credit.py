"""Agent credit, M.1: scoring, the ledger and the record (docs/agent-credit.md)."""

import importlib
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from trading_platform_api.core.models import (
    BrokerOrderSnapshot,
    BrokerOrderStatus,
    CreditEntry,
    DecisionOutcome,
    ExecutionReceipt,
    OrderProposal,
    OrderSide,
    OrderType,
    ProposalStatus,
    ProtectionPlan,
    ProtectiveOrder,
    ProtectiveOrderStatus,
    ResearchDocument,
    ResearchRun,
    ResearchRunStatus,
)
from trading_platform_api.research.credit import ledger as credit
from trading_platform_api.research.credit.ledger import (
    CreditConfig,
    CreditService,
    MarketFacts,
    direction_score,
    leaderboard,
    record,
)
from trading_platform_api.research.parameters import validate_research_parameters
from trading_platform_api.core.sqlite_store import SQLiteStore
from trading_platform_api.core.store import InMemoryStore
from builders import with_defaults


def frame_factory(daily_vol=0.01, seed=1):
    """Synthetic closes: the stock wanders with ``daily_vol`` around a flat benchmark."""
    days = pd.bdate_range("2025-01-01", "2026-12-31")
    rng = np.random.default_rng(seed)
    stock = 100 * np.cumprod(1 + rng.normal(0, daily_vol, len(days)))
    bench = 400 * np.cumprod(1 + np.full(len(days), 0.0002))
    data = {
        "SPY": pd.DataFrame({"Date": days.strftime("%Y-%m-%d"), "Close": bench}),
        "AAPL": pd.DataFrame({"Date": days.strftime("%Y-%m-%d"), "Close": stock}),
    }

    def frame(symbol, start, end):
        table = data.get(symbol, data["AAPL"])
        return table[(table["Date"] >= start) & (table["Date"] <= end)].reset_index(
            drop=True
        )

    return frame


RUN_DEFAULTS = {
    "rating": "Buy",
    "alpha": 0.02,
    "agent_id": "research",
    "symbol": "AAPL",
    "trader": "Buy",
    "plan": "Buy",
    "holding_days": 5,
    "proposal_id": None,
}


def add_run(store, trade_date, **fields):
    """A completed research run with a settled outcome; ``fields`` override RUN_DEFAULTS."""
    f = with_defaults(RUN_DEFAULTS, fields)
    rating, alpha, symbol, trader, plan = f.rating, f.alpha, f.symbol, f.trader, f.plan
    agent_id, holding_days, proposal_id = f.agent_id, f.holding_days, f.proposal_id
    run = ResearchRun(
        symbol=symbol,
        trade_date=trade_date,
        status=ResearchRunStatus.COMPLETED,
        agent_id=agent_id,
        rating=rating,
        deep_model="deep-1",
        quick_model="quick-1",
        trader_proposal={"action": trader} if trader else None,
        investment_plan=f"**Recommendation**: {plan}\n\n**Rationale**: ..."
        if plan
        else "",
        proposal_id=proposal_id,
    )
    store.save_research_run(run)
    resolution = (date.fromisoformat(trade_date) + timedelta(days=7)).isoformat()
    store.save_decision_outcome(
        DecisionOutcome(
            research_run_id=run.id,
            symbol=symbol,
            trade_date=trade_date,
            rating=rating,
            benchmark="SPY",
            holding_days=holding_days,
            raw_return=alpha,
            benchmark_return=0.0,
            alpha_return=alpha,
            resolution_date=resolution,
        )
    )
    return run


def service(store, **config):
    return CreditService(
        store,
        MarketFacts(frame=frame_factory(), benchmark_for=lambda s: "SPY"),
        CreditConfig(**config),
        broker_mode="paper",
    )


def test_direction_scores():
    assert direction_score("Buy", 1.0) == 1.0
    assert direction_score("Buy", -5.0) == -3.0
    assert direction_score("Sell", -1.0) == 1.0
    assert direction_score("Overweight", 1.0) == 0.5
    assert direction_score("Hold", 0.0) == 0.25
    assert direction_score("Hold", 1.0) == -0.5
    assert direction_score("Hold", 4.0) == -1.0


def test_always_hold_scores_worse_than_a_mostly_right_record():
    rng = np.random.default_rng(7)
    moves = rng.normal(0, 1.2, 400)
    hold = np.mean([direction_score("Hold", z) for z in moves])
    # right 60% of the time on the direction of the move
    calls = ["Buy" if (z > 0) == (rng.random() < 0.6) else "Sell" for z in moves]
    mixed = np.mean([direction_score(c, z) for c, z in zip(calls, moves)])
    assert mixed > 0 > hold


@pytest.mark.parametrize("make_store", [InMemoryStore, "sqlite"])
def test_each_role_gets_one_entry_and_reposting_adds_nothing(make_store, tmp_path):
    store = SQLiteStore(tmp_path / "c.db") if make_store == "sqlite" else make_store()
    run = add_run(
        store, "2026-06-01", rating="Buy", alpha=0.03, trader="Sell", plan="Hold"
    )
    posted = service(store).post_pending()
    assert posted == {"direction": 3, "money": 0, "errors": 0}
    entries = {e.role: e for e in store.list_credit_entries()}
    assert set(entries) == {"portfolio_manager", "trader", "research_manager"}
    pm = entries["portfolio_manager"]
    assert pm.key == "portfolio_manager|research|deep-1|v1"
    assert entries["trader"].key == "trader|research|quick-1|v1"
    assert pm.scope == "paper" and pm.research_run_id == run.id
    assert pm.sigma > 0 and pm.z == pytest.approx(0.03 / pm.sigma)
    assert pm.points > 0 > entries["trader"].points
    assert service(store).post_pending() == {"direction": 0, "money": 0, "errors": 0}
    assert len(store.list_credit_entries()) == 3


def test_eval_runs_earn_nothing_and_backtests_keep_their_own_ledger():
    store = InMemoryStore()
    add_run(store, "2026-06-01", agent_id="eval:case")
    add_run(store, "2026-06-01", agent_id="backtest:bt1")
    add_run(store, "2026-06-01", agent_id="research")
    service(store).post_pending()
    scopes = {(e.agent_id, e.scope) for e in store.list_credit_entries()}
    assert scopes == {("backtest:bt1", "backtest"), ("research", "paper")}
    assert all(r["agent_id"] == "research" for r in leaderboard(store))
    assert {r["agent_id"] for r in leaderboard(store, "backtest")} == {"backtest:bt1"}


def test_off_mode_posts_nothing():
    store = InMemoryStore()
    add_run(store, "2026-06-01")
    assert service(store, mode="off").post_pending() == {
        "direction": 0,
        "money": 0,
        "errors": 0,
    }


def test_short_history_uses_the_fallback_volatility():
    store = InMemoryStore()
    add_run(store, "2025-01-03", alpha=0.02, holding_days=4)
    service(store).post_pending()
    entry = next(
        e for e in store.list_credit_entries() if e.role == "portfolio_manager"
    )
    assert entry.sigma == pytest.approx(0.02 * 2)


def test_sector_and_regime_are_recorded():
    store = InMemoryStore()
    store.save_research_documents(
        [
            ResearchDocument(
                id="f1",
                kind="fundamentals",
                symbol="AAPL",
                title="overview",
                body="Name: Apple\nSector: Technology",
                published_at="2026-05-01T00:00:00Z",
            ),
        ]
    )
    add_run(store, "2026-06-01")
    service(store).post_pending()
    entry = store.list_credit_entries()[0]
    assert (
        entry.sector == "Technology" and entry.regime == "flat"
    )  # the benchmark rose ~1%


def filled_buy(store, run_id, **fields):
    f = with_defaults({"quantity": 10, "price": 100.0, "plan": None}, fields)
    quantity, price, plan = f.quantity, f.price, f.plan
    proposal = OrderProposal(
        agent_id="research",
        symbol="AAPL",
        side=OrderSide.BUY,
        quantity=quantity,
        order_type=OrderType.LIMIT,
        limit_price=price,
        status=ProposalStatus.FILLED,
        protection_plan=plan or ProtectionPlan(stop_loss_price=95.0),
        execution=ExecutionReceipt(broker_order_id=f"b-{run_id}", status="filled"),
    )
    store.add_proposal(proposal)
    store.save_broker_order(
        BrokerOrderSnapshot(
            broker_order_id=f"b-{run_id}",
            proposal_id=proposal.id,
            symbol="AAPL",
            side=OrderSide.BUY,
            status=BrokerOrderStatus.FILLED,
            submitted_quantity=quantity,
            filled_quantity=quantity,
            average_fill_price=price,
        )
    )
    return proposal


def test_a_closed_position_adds_money_to_the_portfolio_manager_only():
    store = InMemoryStore()
    proposal = filled_buy(store, "r1")
    run = add_run(store, "2026-06-01", proposal_id=proposal.id)
    proposal.protective_order = ProtectiveOrder(
        symbol="AAPL",
        quantity=10,
        take_profit_price=110,
        stop_loss_price=95,
        status=ProtectiveOrderStatus.TAKE_PROFIT_FILLED,
        fill_price=110.0,
    )
    store.save_proposal(proposal)

    assert service(store).post_pending() == {"direction": 3, "money": 1, "errors": 0}
    entries = {(e.role, e.kind): e for e in store.list_credit_entries()}
    money = entries[("portfolio_manager", "money")]
    assert money.r_multiple == pytest.approx(100 / 50)  # gain 10 x 10, risk 10 x 5
    assert money.s == pytest.approx(0.4 * 2.0) and money.points == 80
    pm = entries[("portfolio_manager", "direction")]
    assert pm.traded and pm.s == pytest.approx(0.6 * pm.s_dir)
    assert not entries[("trader", "direction")].traded
    decision = record(pm.key, store.list_credit_entries()).recent[0]
    assert decision.run_id == run.id and decision.points == pm.points + 80


def test_risk_uses_max_loss_pct_without_a_stop_and_the_smaller_when_both():
    proposal = OrderProposal(
        agent_id="a",
        symbol="AAPL",
        side=OrderSide.BUY,
        quantity=10,
        order_type=OrderType.LIMIT,
        limit_price=100,
        protection_plan=ProtectionPlan(max_loss_pct=4),
    )
    assert credit.initial_risk(proposal, 100.0, 10) == pytest.approx(40.0)
    proposal.protection_plan = ProtectionPlan(stop_loss_price=90, max_loss_pct=4)
    assert credit.initial_risk(proposal, 100.0, 10) == pytest.approx(40.0)


def test_sells_close_lots_first_in_first_out():
    store = InMemoryStore()
    first = filled_buy(store, "a", quantity=5, price=100.0)
    second = filled_buy(store, "b", quantity=5, price=110.0)
    sell = OrderProposal(
        agent_id="research",
        symbol="AAPL",
        side=OrderSide.SELL,
        quantity=6,
        order_type=OrderType.LIMIT,
        limit_price=120,
        status=ProposalStatus.FILLED,
        execution=ExecutionReceipt(broker_order_id="s", status="filled"),
    )
    store.add_proposal(sell)
    store.save_broker_order(
        BrokerOrderSnapshot(
            broker_order_id="s",
            proposal_id=sell.id,
            symbol="AAPL",
            side=OrderSide.SELL,
            status=BrokerOrderStatus.FILLED,
            submitted_quantity=6,
            filled_quantity=6,
            average_fill_price=120.0,
        )
    )
    lots = credit.closed_lots(store)
    assert [(lot.proposal.id, lot.gain) for lot in lots] == [(first.id, 100.0)]
    assert second.id not in {lot.proposal.id for lot in lots}


def entry(run_id, s, resolution, **fields):
    f = with_defaults(
        {"trade_date": None, "key": "portfolio_manager|a|m|v1", "symbol": None}, fields
    )
    trade_date, key, symbol = f.trade_date, f.key, f.symbol
    return CreditEntry(
        id=f"{run_id}:pm:direction",
        kind="direction",
        key=key,
        role="portfolio_manager",
        research_run_id=run_id,
        scope="paper",
        symbol=symbol or run_id,
        trade_date=trade_date or resolution,
        resolution_date=resolution,
        rating="Buy",
        alpha=s / 10,
        z=s,
        s_dir=s,
        s=s,
        points=round(100 * s),
    )


def test_reliability_is_shrunk_and_a_short_streak_barely_moves_it():
    entries = [entry(f"r{i}", 1.0, "2026-06-01") for i in range(5)]
    rec = record("portfolio_manager|a|m|v1", entries, as_of="2026-06-01")
    assert rec.reliability == pytest.approx(5 / 25)
    assert rec.balance == 1500
    assert rec.tier == "standard"  # too few decisions for a tier


def test_overlapping_windows_share_a_weight():
    entries = [
        entry(
            f"r{i}",
            1.0,
            f"2026-06-{8 + i:02d}",
            trade_date=f"2026-06-{1 + i:02d}",
            symbol="AAPL",
        )
        for i in range(5)
    ]
    rec = record("portfolio_manager|a|m|v1", entries, as_of="2026-06-12")
    assert sum(d.weight for d in rec.recent) == pytest.approx(1.0)


def test_older_decisions_count_less():
    old = record(
        "portfolio_manager|a|m|v1", [entry("o", 1.0, "2026-01-02")], as_of="2026-06-01"
    )
    new = record(
        "portfolio_manager|a|m|v1", [entry("n", 1.0, "2026-06-01")], as_of="2026-06-01"
    )
    assert 0 < old.reliability < new.reliability


def test_tiers_follow_the_record():
    config = CreditConfig(min_decisions=20)
    good = [entry(f"g{i}", 1.0, "2026-06-01") for i in range(60)]
    bad = [entry(f"b{i}", -1.0, "2026-06-01") for i in range(60)]
    poor = [entry(f"p{i}", -0.3 if i % 3 else 0.1, "2026-06-01") for i in range(60)]
    key = "portfolio_manager|a|m|v1"
    assert record(key, good, "2026-06-01", config).tier == "trusted"
    assert record(key, bad, "2026-06-01", config).tier == "probation"
    assert record(key, poor, "2026-06-01", config).tier == "watch"
    # entries resolved after as_of are not known yet
    assert record(key, good, "2026-05-31", config).decisions == 0


def test_credit_parameters_are_validated():
    assert validate_research_parameters(
        {"credit_mode": "Prompt", "credit_pin_days": 30}
    ) == {"credit_mode": "prompt", "credit_pin_days": 30}
    with pytest.raises(ValueError, match="credit_mode"):
        validate_research_parameters({"credit_mode": "always"})
    with pytest.raises(ValueError, match="credit_trusted_multiplier"):
        validate_research_parameters({"credit_trusted_multiplier": 2})
    assert CreditConfig.from_params({"credit_mode": "size"}).mode == "size"


def test_credit_routes(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DB_PATH", str(tmp_path / "api.db"))
    import trading_platform_api.api.wiring as wiring
    from trading_platform_api.main import app

    wiring = importlib.reload(wiring)
    add_run(wiring.repository, "2026-06-01")
    CreditService(
        wiring.repository, MarketFacts(frame=frame_factory()), broker_mode="paper"
    ).post_pending()
    client = TestClient(app)
    board = client.get("/agents/credit").json()
    assert board["mode"] == "observe"
    pm = next(a for a in board["agents"] if a["role"] == "portfolio_manager")
    assert pm["decisions"] == 1 and pm["review_rate"] == 0.0
    ledger = client.get("/agents/credit/ledger", params={"key": pm["key"]}).json()
    assert len(ledger["entries"]) == 1
    assert client.get("/agents/credit?scope=other").status_code == 400
    assert client.get("/agents/credit?as_of=junk").status_code == 400


def test_a_filled_buy_without_measurable_risk_keeps_full_direction_weight():
    store = InMemoryStore()
    proposal = filled_buy(
        store, "nr", plan=ProtectionPlan(stop_loss_price=101.0)
    )  # stop above entry
    add_run(store, "2026-06-01", proposal_id=proposal.id)
    service(store).post_pending()
    pm = next(e for e in store.list_credit_entries() if e.role == "portfolio_manager")
    assert not pm.traded and pm.s == pytest.approx(pm.s_dir)


def test_scope_comes_from_the_run_when_it_recorded_one():
    store = InMemoryStore()
    run = add_run(store, "2026-06-01")
    run.broker_mode = "robinhood"
    store.save_research_run(run)
    service(store).post_pending()  # the service itself says paper
    assert {e.scope for e in store.list_credit_entries()} == {"live"}


def test_one_bad_run_does_not_stop_the_rest():
    store = InMemoryStore()
    add_run(store, "2026-06-01")
    bad = add_run(store, "2026-06-02")
    bad.trade_date = "2026-13-01"
    store.save_research_run(bad)
    posted = service(store).post_pending()
    assert posted["errors"] == 1 and posted["direction"] == 3


def test_a_pipe_in_a_model_name_does_not_break_the_key():
    key = credit.credit_key("trader", "research", "llama|instruct", "1")
    assert credit.split_key(key) == {
        "role": "trader",
        "agent_id": "research",
        "model": "llama/instruct",
        "prompt_version": "1",
    }
