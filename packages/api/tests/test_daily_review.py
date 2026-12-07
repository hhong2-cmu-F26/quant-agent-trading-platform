import sys
from datetime import date
from pathlib import Path

API_DIR = Path(__file__).resolve().parents[1]
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from trading_platform_api.ops.daily_review import DailyReviewService
from trading_platform_api.core.models import (
    AccountState,
    Agent,
    AgentRole,
    AgentTask,
    BacktestRecord,
    BrokerOrderSnapshot,
    BrokerOrderStatus,
    ObservationRecord,
    OrderSide,
    PortfolioPosition,
)
from trading_platform_api.core.store import InMemoryStore


def test_daily_review_generates_durable_account_trade_and_observation_summary():
    store = InMemoryStore()
    store.save_account_state(
        AccountState(buying_power=15_000, cash=10_000, equity=25_000)
    )
    store.save_position(PortfolioPosition(symbol="AAPL", quantity=2, average_price=150))
    store.save_broker_order(
        BrokerOrderSnapshot(
            broker_order_id="bo_1",
            proposal_id="proposal_1",
            symbol="AAPL",
            side=OrderSide.BUY,
            status=BrokerOrderStatus.FILLED,
            submitted_quantity=2,
            filled_quantity=2,
            average_fill_price=151,
        )
    )
    store.save_backtest(
        BacktestRecord(
            strategy_id="momentum_v1",
            symbol="AAPL",
            metrics={"return_pct": 12.5, "max_drawdown_pct": -3.2, "trade_count": 4},
        )
    )
    store.save_observation(
        ObservationRecord(
            symbol="MSFT",
            strategy_id="breakout_watch",
            trigger_kind="volume_breakout",
            risk_level="medium",
        )
    )

    report = DailyReviewService(store).generate(
        report_date=date(2026, 7, 4), notes="daily close"
    )

    assert report.report_date == date(2026, 7, 4)
    assert report.account_summary["equity"] == 25_000
    assert report.account_summary["gross_position_exposure"] == 300
    assert report.trade_summary["filled_order_count"] == 1
    assert report.performance_summary["best_return_pct"] == 12.5
    assert report.next_observation_focus[0]["symbol"] == "MSFT"
    assert store.get_daily_report(report.id).notes == "daily close"
    assert store.list_audit_events()[-1]["event_type"] == "daily_review_generated"


def test_daily_review_flags_missing_account_and_failed_tasks():
    store = InMemoryStore()
    agent = store.add_agent(Agent(name="monitor", role=AgentRole.MONITORING))
    failed_task = AgentTask(agent_id=agent.id, kind="daily_review.generate")
    failed_task.status = "failed"
    store.save_task(failed_task)

    report = DailyReviewService(store).generate()

    assert "account state has not been synced" in report.anomalies
    assert "failed worker tasks require review" in report.anomalies


def test_daily_review_reports_the_days_realized_gain_and_llm_costs(monkeypatch):
    from datetime import UTC, datetime

    from trading_platform_api.core.models import ResearchRun

    store = InMemoryStore()
    store.audit(
        "realized_results_recorded",
        supported=True,
        start="2026-07-01",
        end="2026-07-06",
        trade_span="3month",
        window=None,
        by_strategy={},
        trades=[
            {
                "symbol": "AAPL",
                "strategy_id": "s1",
                "date": "2026-07-06",
                "realized_gain": 12.5,
            },
            {
                "symbol": "MSFT",
                "strategy_id": "s1",
                "date": "2026-07-06",
                "realized_gain": -2.5,
            },
            {
                "symbol": "NVDA",
                "strategy_id": "s2",
                "date": "2026-07-02",
                "realized_gain": 40.0,
            },
        ],
    )
    store.save_research_run(
        ResearchRun(
            symbol="AAPL",
            trade_date="2026-07-06",
            created_at=datetime(2026, 7, 6, 13, tzinfo=UTC),
            usage={"total_tokens": 250_000},
        )
    )
    store.save_research_run(
        ResearchRun(
            symbol="AAPL",
            trade_date="2026-07-02",
            created_at=datetime(2026, 7, 2, 13, tzinfo=UTC),
            usage={"total_tokens": 999},
        )
    )
    monkeypatch.setenv("TRADING_PLATFORM_LLM_USD_PER_MILLION_TOKENS", "8")

    report = DailyReviewService(store).generate(report_date=date(2026, 7, 6))

    assert report.trade_summary["realized_pnl"]["realized_gain"] == 10.0
    assert report.trade_summary["realized_pnl"]["trade_count"] == 2
    assert report.trade_summary["costs"] == {
        "llm_tokens": 250_000,
        "research_runs": 1,
        "llm_cost_usd": 2.0,
        "broker_fees": 0.0,
    }


def test_daily_review_leaves_realized_gain_empty_outside_the_recorded_window(
    monkeypatch,
):
    monkeypatch.delenv("TRADING_PLATFORM_LLM_USD_PER_MILLION_TOKENS", raising=False)
    store = InMemoryStore()
    assert (
        DailyReviewService(store)
        .generate(report_date=date(2026, 7, 6))
        .trade_summary["realized_pnl"]
        is None
    )
    store.audit(
        "realized_results_recorded",
        supported=True,
        start="2026-06-01",
        end="2026-06-30",
        trade_span="3month",
        window=None,
        by_strategy={},
        trades=[],
    )
    report = DailyReviewService(store).generate(report_date=date(2026, 7, 6))
    assert report.trade_summary["realized_pnl"] is None
    assert report.trade_summary["costs"]["llm_cost_usd"] is None
