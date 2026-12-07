from datetime import UTC, datetime, timedelta

import pytest

from trading_platform_api.core.market_data import PriceBar
from trading_platform_api.research.evals.backtest import (
    BacktestGrid,
    STRATEGY_ID,
    backtest_summary,
    run_research_backtest,
)
from trading_platform_api.strategies.scoring import StrategyScorer
from trading_platform_api.core.store import InMemoryStore
from test_research_service import make_service


def add_spy(store):
    start = datetime(2024, 6, 1, tzinfo=UTC)
    store.save_price_bars(
        [
            PriceBar(
                symbol="SPY",
                timestamp=start + timedelta(days=i),
                open=400,
                high=401,
                low=399,
                close=400,
            )
            for i in range(220)
        ]
    )


def test_backtest_runs_grid_settles_and_records_decision_metrics():
    store = InMemoryStore()
    service = make_service(store)
    add_spy(store)
    record = run_research_backtest(
        service, BacktestGrid(["aapl"], "2024-12-02", "2024-12-13", every_n_days=7)
    )

    assert record.strategy_id == STRATEGY_ID and record.symbol == "AAPL"
    assert len(record.result["research_run_ids"]) == 2
    runs = [store.get_research_run(i) for i in record.result["research_run_ids"]]
    assert {r.trade_date for r in runs} == {"2024-12-02", "2024-12-09"}
    assert all(r.agent_id == f"backtest:{record.id}" for r in runs)
    metrics = record.metrics
    assert metrics["decision_count"] == 2 and metrics["unsettled_count"] == 0
    assert (
        metrics["by_rating"]["Overweight"]["hit_rate"] == 1.0
    )  # rising AAPL, flat SPY
    assert "return_pct" not in metrics and "trade_count" not in metrics
    assert store.list_proposals() == []
    assert store.list_backtests()[0].id == record.id
    card = StrategyScorer().score([record])[0]
    assert (
        card.strategy_id == STRATEGY_ID
        and card.rank is None
        and card.directional_hit_rate == 1.0
    )
    assert backtest_summary(record)["directional_hit_rate"] == 1.0


def test_backtest_rejects_oversized_or_empty_grids():
    service = make_service(InMemoryStore())
    with pytest.raises(ValueError, match="over the limit"):
        run_research_backtest(
            service,
            BacktestGrid(
                ["AAPL", "MSFT"],
                "2024-01-01",
                "2024-12-31",
                every_n_days=1,
                max_cells=10,
            ),
        )
    with pytest.raises(ValueError, match="no trading days"):
        run_research_backtest(
            service, BacktestGrid(["AAPL"], "2024-12-07", "2024-12-08")
        )


def test_research_backtest_worker_task():
    from trading_platform_api.ops.agent_os import AgentOS
    from trading_platform_api.broker.gateway import MockRobinhoodGateway
    from trading_platform_api.core.models import Agent, AgentRole, AgentTask
    from trading_platform_api.trading.orders import OrderWorkflow
    from trading_platform_api.trading.risk import RiskEngine
    from trading_platform_api.ops.worker import build_default_worker

    store = InMemoryStore()
    service = make_service(store)
    add_spy(store)
    worker = build_default_worker(
        store,
        OrderWorkflow(store, RiskEngine(), MockRobinhoodGateway()),
        research=service,
    )
    agent = AgentOS(store).register_agent(
        Agent(name="researcher", role=AgentRole.MARKET_RESEARCH)
    )
    AgentOS(store).create_task(
        AgentTask(
            agent_id=agent.id,
            kind="research.backtest",
            payload={
                "symbols": ["AAPL"],
                "start_date": "2024-12-02",
                "end_date": "2024-12-06",
                "every_n_days": 2,
            },
        )
    )
    assert worker.run_once().succeeded == 1
    result = store.list_tasks(status="completed")[0].result
    assert result["strategy_id"] == STRATEGY_ID and result["decision_count"] == 3
    assert store.get_backtest(result["backtest_id"]).metrics["decision_count"] == 3
