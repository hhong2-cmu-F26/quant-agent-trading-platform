"""Offline Q regression fixtures, including a rotating historical universe."""

from datetime import date, datetime, timedelta, UTC
from math import sin
import pytest

from test_backtest import bars
from test_mandate import book, create
from test_paper_broker import setup, place, order, run, bar
from trading_platform_api.core.models import AccountState, OrderProposalCreate
from trading_platform_api.core.market_data import PriceBar
from trading_platform_api.core.store import InMemoryStore
from trading_platform_api.data.market_calendar import is_trading_day
from trading_platform_api.strategies.backtest import (
    MomentumBacktestConfig,
    MomentumBacktestEngine,
)
from trading_platform_api.strategies.fills import Costs, fill
from trading_platform_api.strategies import ranked
from trading_platform_api.strategies.universe import (
    RankedConfig,
    UniverseConfig,
    history,
    factors,
)
from trading_platform_api.strategies.scoring import StrategyScorer
from trading_platform_api.strategies.validation import require_proven


def test_daily_execution():
    b = bar(3, 100, 102, 98, 101)
    assert fill(b, ("buy", 1, 97), Costs()) is None
    assert fill(b, ("sell", 1, 103), Costs()) is None
    assert fill(b, ("buy", 1, None), Costs()).price == pytest.approx(100.05)
    assert fill(b, ("sell", 1, None), Costs()).price == pytest.approx(99.95)
    b.volume = 1000
    v = Costs(model="volume_share")
    partial = fill(b, ("buy", 50, None), v)
    assert partial.quantity == 25 and partial.price == pytest.approx(100.00625)
    assert fill(b, ("buy", 50, None), v, 25) is None
    b.volume = 0
    assert fill(b, ("buy", 1, None), Costs()) is None


def test_split_and_last_bar_mark():
    series = bars(count=9)
    config = MomentumBacktestConfig(lookback=5, min_momentum=0.01)
    engine = MomentumBacktestEngine(config)
    assert not engine.run(series[:5]).trades
    normal = engine.run(series)
    for i, b in enumerate(series):
        b.price_basis = "as_traded"
        if i >= 6:
            b.split_ratio = 2 if i == 6 else 1
            for k in ("open", "close", "high", "low"):
                setattr(b, k, getattr(b, k) / 2)
    result = engine.run(series)
    assert result.metrics.return_pct == normal.metrics.return_pct
    assert result.portfolio.positions["AAPL"].quantity == 2 * normal.trades[0].quantity
    assert result.metrics.total_cost > 0 and len(result.trades) == 1
    assert result.final_mark["kind"] == "mark"


def test_paper_split_applies_once(setup):
    store, broker, _ = setup
    place(broker, order(limit=101))
    store.save_price_bars([bar(3, 100, 101, 99, 100)])
    before = run(broker.get_positions())[0]
    b = bar(6, 50, 51, 49, 50)
    b.price_basis = "as_traded"
    b.split_ratio = 2
    previous = store.list_price_bars("AAPL")
    store.save_price_bars(
        [x.model_copy(update={"price_basis": "as_traded"}) for x in previous] + [b]
    )
    for _ in range(2):
        after = run(broker.get_positions())[0]
        assert after.quantity == before.quantity * 2
        assert after.average_price == before.average_price / 2


def test_risk_controls(book):
    policy, build, agent = book
    policy["restricted_symbols"] = ["aapl"]
    wf = build()
    for side in ("buy", "sell"):
        assert "mandate.restricted_symbols" in create(wf, agent, side=side).risk.reasons
    wf.store.save_account_state(AccountState(cash=10, buying_power=10000, equity=250))
    assert "leverage" in create(wf, agent, symbol="MSFT").risk.reasons[0]
    with pytest.raises(ValueError, match="validated paper"):
        wf.create_proposal(
            OrderProposalCreate(
                agent_id=agent,
                symbol="MSFT",
                side="buy",
                quantity=1,
                strategy_id="ranked_momentum_us_v1",
            )
        )


def rotating_store():
    store = InMemoryStore()
    start = date(2022, 10, 1)
    days = [start + timedelta(days=i) for i in range(850)]
    days = [d for d in days if is_trading_day(d)]
    for j in range(21):
        rows = []
        for i, d in enumerate(days):
            value = 100 if j == 20 else 50 + 8 * sin(i / 42 + j * 0.31)
            rows.append(
                PriceBar(
                    symbol="SPY" if j == 20 else f"Q{j}",
                    timestamp=datetime.combine(d, datetime.min.time(), UTC),
                    open=value,
                    low=value * 0.98,
                    high=value * 1.02,
                    close=value,
                    volume=1000000,
                    price_basis="as_traded",
                    split_ratio=1,
                )
            )
        store.save_price_bars(rows)
    return store


def test_ranked_monthly_simulation(monkeypatch):
    monkeypatch.delenv("TRADING_PLATFORM_MANDATE_PATH", raising=False)
    store = rotating_store()
    cfg = RankedConfig(start=date(2024, 1, 2), end=date(2024, 12, 31))
    data = history(store, cfg, cfg.end)
    ranking = factors(data, cfg.start, cfg)
    assert len(ranking) == 20
    data["Q1"][cfg.start].close = 9999
    assert ranking == factors(data, cfg.start, cfg)
    data["Q1"][cfg.start].close = data["Q1"][cfg.start].open
    record = ranked.backtest(store, cfg)
    assert len(record.result["rebalances"]) == 12
    assert record.validation["round_trips"] >= 2
    assert record.validation["permutation_p"] is not None
    assert record.validation["sharpe_95"] is not None
    assert record.metrics["total_cost"] > 0 and record.metrics["turnover"] > 0
    card = StrategyScorer().score([record])[0]
    assert (
        card.benchmarks["SPY"] == 0 and card.benchmarks["long_momentum_v1"] is not None
    )
    assert card.survivorship == "not controlled"
    with pytest.raises(ValueError, match="proven"):
        require_proven(record)
    assert not store.list_proposals()


def test_split_cannot_trigger_an_earlier_bracket(setup):
    from trading_platform_api.broker.gateway import ExitBracket

    store, broker, _ = setup
    place(broker, order(limit=101))
    store.save_price_bars([bar(3, 100, 101, 99, 100)])
    held = run(broker.get_positions())[0].quantity
    receipt = run(
        broker.place_protective_order(ExitBracket("AAPL", held, 110, 95), "test")
    )
    previous = store.list_price_bars("AAPL") + [bar(6, 100, 103, 98, 101)]
    b = bar(7, 50, 51, 49, 50)
    b.price_basis = "as_traded"
    b.split_ratio = 2
    store.save_price_bars(
        [x.model_copy(update={"price_basis": "as_traded"}) for x in previous] + [b]
    )
    for _ in range(2):
        assert (
            run(broker.get_protective_order(receipt.broker_order_id)).status == "active"
        )
        assert run(broker.get_positions())[0].quantity == held * 2


def test_costs_and_duplicate_batches(book):
    from types import SimpleNamespace

    _, build, agent = book
    wf = build()
    wf.broker.broker_name = "paper"
    wf.broker.costs = Costs()
    with pytest.raises(ValueError, match="execution costs"):
        ranked.propose(wf, UniverseConfig(costs=Costs(bps=1)), agent, "a")
    plan = {"date": "2025-01-02", "orders": [("AAA", 2, 100)]}
    record = SimpleNamespace(id="abc")
    proposal = ranked._batch(wf, plan, agent, record)[0]
    assert proposal.protection_plan.stop_loss_price == 97
    with pytest.raises(ValueError, match="already recorded"):
        ranked._batch(wf, plan, agent, record)
    with pytest.raises(ValueError, match="registry"):
        run(wf.submit(proposal.id))


def test_config_coercion_and_final_features():
    from trading_platform_api.strategies.backtest import momentum_backtest_config

    config = momentum_backtest_config({"lookback": "5", "min_momentum": "0.01"})
    assert config.lookback == 5
    series = bars()
    result = MomentumBacktestEngine(config).run(series)
    assert result.final_features.timestamp == series[-2].timestamp
    assert result.trades[0].timestamp < result.final_features.timestamp


def test_unverified_universe_and_split_ownership():
    from trading_platform_api.core.models import (
        BrokerOrderSnapshot,
        OrderProposal,
        ResearchDocument,
    )

    store = InMemoryStore()
    stamp = datetime(2025, 1, 3, tzinfo=UTC)
    store.save_research_documents(
        [
            ResearchDocument(
                id="a",
                symbol="US",
                kind="universe_membership",
                source="fixture",
                availability_status="verified",
                published_at=stamp,
                body='["AAPL","XYZ"]',
            )
        ]
    )
    assert not ranked._coverage(store, {"AAPL": {stamp.date(): 1}}, [date(2025, 2, 3)])
    proposal = store.add_proposal(
        OrderProposal(
            agent_id="agent",
            symbol="AAPL",
            side="buy",
            quantity=10,
            order_type="limit",
            strategy_id=ranked.STRATEGY,
        )
    )
    store.save_broker_order(
        BrokerOrderSnapshot(
            broker_order_id="b",
            proposal_id=proposal.id,
            symbol="AAPL",
            side="buy",
            status="filled",
            submitted_quantity=10,
            filled_quantity=10,
            raw={"filled_date": "2025-01-03"},
        )
    )
    split_bar = bar(6, 50, 51, 49, 50)
    split_bar.price_basis = "as_traded"
    split_bar.split_ratio = 2
    store.save_price_bars([split_bar])
    assert ranked._owned(store, "2025-01-03")["AAPL"] == 10
    assert ranked._owned(store, "2025-01-06")["AAPL"] == 20
