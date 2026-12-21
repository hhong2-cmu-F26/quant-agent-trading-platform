from datetime import datetime, timedelta, timezone

from trading_platform_api.ops.agent_os import AgentOS
from trading_platform_api.strategies.backtest import (
    MomentumBacktestConfig,
    MomentumBacktestEngine,
    backtest_record_from_result,
)
from trading_platform_api.broker.gateway import MockRobinhoodGateway
from trading_platform_api.trading.execution_policy import (
    ExecutionPolicy,
    ExecutionPolicyConfig,
)
from trading_platform_api.core.market_data import PriceBar
from trading_platform_api.core.models import (
    AccountState,
    Agent,
    AgentRole,
    AgentTask,
    BrokerOrderSnapshot,
    BrokerOrderStatus,
    OrderProposalCreate,
    OrderSide,
    OrderType,
    PortfolioPosition,
    ProtectionPlan,
)
from trading_platform_api.trading.orders import OrderWorkflow
from trading_platform_api.trading.risk import RiskEngine
from trading_platform_api.core.store import InMemoryStore
from trading_platform_api.ops.worker import build_default_worker


def bar_payload():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return [
        {
            "symbol": "AAPL",
            "timestamp": (start + timedelta(days=index)).isoformat(),
            "open": 100 + index,
            "high": 101 + index,
            "low": 99 + index,
            "close": 100 + index,
            "volume": 1_000_000,
        }
        for index in range(30)
    ]


def build_worker_context():
    store = InMemoryStore()
    agent_os = AgentOS(store)
    broker = MockRobinhoodGateway(
        account=AccountState(buying_power=25_000, cash=20_000, equity=30_000),
        positions=[PortfolioPosition(symbol="AAPL", quantity=2, average_price=150)],
    )
    workflow = OrderWorkflow(
        store,
        RiskEngine(),
        broker,
        ExecutionPolicy(ExecutionPolicyConfig(allow_auto_submit=True)),
    )
    worker = build_default_worker(store, workflow)
    return store, agent_os, worker, workflow, broker


def test_worker_processes_momentum_task_and_creates_order_proposal():
    store, agent_os, worker, _, _ = build_worker_context()
    agent = agent_os.register_agent(
        Agent(name="quant-worker-agent", role=AgentRole.QUANT_RESEARCH)
    )
    task = agent_os.create_task(
        AgentTask(
            agent_id=agent.id,
            kind="quant.momentum_proposal",
            payload={
                "bars": bar_payload(),
                "lookback": 20,
                "min_momentum": 0.01,
                "target_notional": 1_000,
            },
        )
    )

    summary = worker.run_once()
    completed = store.get_task(task.id)

    assert summary.processed == 1
    assert summary.succeeded == 1
    assert completed.status == "completed"
    assert completed.result["proposal_created"] is True
    assert store.get_proposal(completed.result["proposal_id"]) is not None


def test_worker_marks_unknown_task_kind_failed():
    store, agent_os, worker, _, _ = build_worker_context()
    agent = agent_os.register_agent(
        Agent(name="bad-task-agent", role=AgentRole.MONITORING)
    )
    task = agent_os.create_task(AgentTask(agent_id=agent.id, kind="unknown.kind"))

    summary = worker.run_once()
    failed = store.get_task(task.id)

    assert summary.failed == 1
    assert failed.status == "failed"
    assert "no handler registered" in failed.error


def test_worker_can_create_momentum_proposal_from_stored_bars():
    store, agent_os, worker, _, _ = build_worker_context()
    store.save_price_bars([PriceBar.model_validate(item) for item in bar_payload()])
    agent = agent_os.register_agent(
        Agent(name="stored-bars-agent", role=AgentRole.QUANT_RESEARCH)
    )
    task = agent_os.create_task(
        AgentTask(
            agent_id=agent.id,
            kind="quant.momentum_proposal",
            payload={
                "symbol": "AAPL",
                "lookback": 20,
                "min_momentum": 0.01,
                "target_notional": 1_000,
            },
        )
    )

    summary = worker.run_once()
    completed = store.get_task(task.id)

    assert summary.succeeded == 1
    assert completed.result["proposal_created"] is True
    assert store.get_proposal(completed.result["proposal_id"]).symbol == "AAPL"


def test_worker_can_run_market_data_quality_check():
    store, agent_os, worker, _, _ = build_worker_context()
    store.save_price_bars([PriceBar.model_validate(item) for item in bar_payload()])
    agent = agent_os.register_agent(
        Agent(name="quality-agent", role=AgentRole.DATA_QUALITY)
    )
    task = agent_os.create_task(
        AgentTask(
            agent_id=agent.id,
            kind="market_data.quality_check",
            payload={"symbol": "AAPL", "limit": 30},
        )
    )

    summary = worker.run_once()
    completed = store.get_task(task.id)

    assert summary.succeeded == 1
    assert completed.status == "completed"
    assert completed.result["passed"] is True
    assert completed.result["symbol"] == "AAPL"


def test_worker_can_run_momentum_backtest_from_stored_bars():
    store, agent_os, worker, _, _ = build_worker_context()
    store.save_price_bars([PriceBar.model_validate(item) for item in bar_payload()])
    agent = agent_os.register_agent(
        Agent(name="backtest-agent", role=AgentRole.BACKTEST)
    )
    task = agent_os.create_task(
        AgentTask(
            agent_id=agent.id,
            kind="backtest.momentum",
            payload={
                "symbol": "AAPL",
                "lookback": 20,
                "min_momentum": 0.01,
                "target_notional": 1_000,
            },
        )
    )

    summary = worker.run_once()
    completed = store.get_task(task.id)

    assert summary.succeeded == 1
    assert completed.status == "completed"
    assert completed.result["record"]["symbol"] == "AAPL"
    assert completed.result["result"]["metrics"]["trade_count"] == 2
    assert store.get_backtest(completed.result["backtest_id"]) is not None


def test_worker_can_rank_persisted_backtests():
    store, agent_os, worker, _, _ = build_worker_context()
    config = MomentumBacktestConfig(
        lookback=20, min_momentum=0.01, target_notional=1_000
    )
    result = MomentumBacktestEngine(config).run(
        [PriceBar.model_validate(item) for item in bar_payload()]
    )
    store.save_backtest(backtest_record_from_result(result, config))
    agent = agent_os.register_agent(
        Agent(name="scoring-agent", role=AgentRole.QUANT_RESEARCH)
    )
    task = agent_os.create_task(
        AgentTask(
            agent_id=agent.id,
            kind="strategy.score_backtests",
            payload={"symbol": "AAPL", "limit": 10},
        )
    )

    summary = worker.run_once()
    completed = store.get_task(task.id)

    assert summary.succeeded == 1
    assert completed.status == "completed"
    assert completed.result["score_count"] == 1
    assert completed.result["scores"][0]["rank"] == 1
    assert completed.result["scores"][0]["symbol"] == "AAPL"


def test_worker_can_sync_portfolio_from_broker():
    store, agent_os, worker, _, _ = build_worker_context()
    agent = agent_os.register_agent(
        Agent(name="portfolio-agent", role=AgentRole.MONITORING)
    )
    task = agent_os.create_task(AgentTask(agent_id=agent.id, kind="portfolio.sync"))

    summary = worker.run_once()
    completed = store.get_task(task.id)

    assert summary.succeeded == 1
    assert completed.status == "completed"
    assert completed.result["account"]["buying_power"] == 25_000
    assert completed.result["position_count"] == 1
    assert store.get_position("AAPL").quantity == 2


def test_worker_can_fetch_broker_quotes():
    store, agent_os, worker, _, _ = build_worker_context()
    agent = agent_os.register_agent(
        Agent(name="quote-agent", role=AgentRole.MARKET_RESEARCH)
    )
    task = agent_os.create_task(
        AgentTask(
            agent_id=agent.id,
            kind="market_data.quote_snapshot",
            payload={"symbols": ["aapl", "msft"]},
        )
    )

    summary = worker.run_once()
    completed = store.get_task(task.id)

    assert summary.succeeded == 1
    assert completed.status == "completed"
    assert completed.result["quote_count"] == 2
    assert completed.result["quotes"][0]["symbol"] == "AAPL"


def test_worker_can_check_broker_tradability():
    store, agent_os, worker, _, _ = build_worker_context()
    agent = agent_os.register_agent(
        Agent(name="tradability-agent", role=AgentRole.RISK)
    )
    task = agent_os.create_task(
        AgentTask(
            agent_id=agent.id,
            kind="market_data.tradability_check",
            payload={"symbols": ["aapl", "zzzz"]},
        )
    )

    summary = worker.run_once()
    completed = store.get_task(task.id)

    assert summary.succeeded == 1
    assert completed.status == "completed"
    assert completed.result["tradability_count"] == 2
    assert completed.result["tradability"][0]["state"] == "tradable"
    assert completed.result["tradability"][1]["state"] == "not_tradable"


def test_worker_can_reconcile_submitted_broker_orders():
    import asyncio

    store, agent_os, worker, workflow, broker = build_worker_context()
    execution_agent = agent_os.register_agent(
        Agent(name="execution-agent", role=AgentRole.EXECUTION)
    )
    proposal = workflow.create_proposal(
        OrderProposalCreate(
            agent_id=execution_agent.id,
            symbol="AAPL",
            side=OrderSide.BUY,
            quantity=2,
            order_type=OrderType.LIMIT,
            limit_price=100,
            protection_plan={"max_loss_pct": 5},
        )
    )
    workflow.risk_review(proposal.id)
    workflow.protection_review(proposal.id)
    asyncio.run(workflow.broker_review(proposal.id))
    workflow.approve_for_execution(proposal.id)
    submitted = asyncio.run(workflow.submit(proposal.id))
    broker.order_snapshots[submitted.execution.broker_order_id] = BrokerOrderSnapshot(
        broker_order_id=submitted.execution.broker_order_id,
        proposal_id=submitted.id,
        symbol="AAPL",
        side=OrderSide.BUY,
        status=BrokerOrderStatus.FILLED,
        submitted_quantity=2,
        filled_quantity=2,
        average_fill_price=101.25,
    )
    monitor_agent = agent_os.register_agent(
        Agent(name="broker-sync-agent", role=AgentRole.MONITORING)
    )
    task = agent_os.create_task(
        AgentTask(agent_id=monitor_agent.id, kind="broker.reconcile_submitted")
    )

    summary = worker.run_once()
    completed = store.get_task(task.id)

    assert summary.succeeded == 1
    assert completed.status == "completed"
    assert completed.result["reconciled"] == 1
    assert store.get_proposal(proposal.id).status == "filled"


def test_worker_can_record_and_update_observations():
    store, agent_os, worker, _, _ = build_worker_context()
    agent = agent_os.register_agent(
        Agent(name="observation-agent", role=AgentRole.QUANT_RESEARCH)
    )
    record_task = agent_os.create_task(
        AgentTask(
            agent_id=agent.id,
            kind="observation.record",
            payload={
                "symbol": "aapl",
                "strategy_id": "candidate_rule_v1",
                "trigger_kind": "volume_breakout",
                "timeframe": "1h",
                "risk_level": "medium",
                "rationale": "observe before live promotion",
                "evidence": {"volume_ratio": 2.1},
            },
        )
    )

    first_summary = worker.run_once()
    recorded = store.get_task(record_task.id)
    observation_id = recorded.result["observation"]["id"]
    update_task = agent_os.create_task(
        AgentTask(
            agent_id=agent.id,
            kind="observation.update",
            payload={
                "observation_id": observation_id,
                "status": "rejected",
                "follow_up": {"forward_24h_return_pct": -3.4, "would_hit_stop": True},
            },
        )
    )
    second_summary = worker.run_once()
    updated = store.get_task(update_task.id)

    assert first_summary.succeeded == 1
    assert second_summary.succeeded == 1
    assert recorded.result["observation"]["symbol"] == "AAPL"
    assert updated.result["observation"]["status"] == "rejected"
    assert store.get_observation(observation_id).follow_up["would_hit_stop"] is True


def test_worker_can_run_live_safety_check():
    store, agent_os, worker, _, _ = build_worker_context()
    store.save_account_state(
        AccountState(buying_power=25_000, cash=20_000, equity=30_000)
    )
    store.save_position(PortfolioPosition(symbol="AAPL", quantity=2, average_price=150))
    store.save_price_bars([PriceBar.model_validate(item) for item in bar_payload()])
    agent = agent_os.register_agent(
        Agent(name="safety-agent", role=AgentRole.MONITORING)
    )
    task = agent_os.create_task(
        AgentTask(
            agent_id=agent.id,
            kind="live.safety_check",
            payload={"max_market_data_age_seconds": 60 * 60 * 24 * 365},
        )
    )

    summary = worker.run_once()
    completed = store.get_task(task.id)

    assert summary.succeeded == 1
    assert completed.status == "completed"
    assert completed.result["passed"] is True
    assert completed.result["issue_count"] == 0


def test_worker_can_run_protection_review():
    store, agent_os, worker, workflow, _ = build_worker_context()
    agent = agent_os.register_agent(
        Agent(name="protection-worker-agent", role=AgentRole.RISK)
    )
    proposal = workflow.create_proposal(
        OrderProposalCreate(
            agent_id=agent.id,
            symbol="AAPL",
            side=OrderSide.BUY,
            quantity=1,
            order_type=OrderType.LIMIT,
            limit_price=100,
            protection_plan=ProtectionPlan(
                stop_loss_price=95, take_profit_price=110, max_loss_pct=5
            ),
        )
    )
    task = agent_os.create_task(
        AgentTask(
            agent_id=agent.id,
            kind="protection.review",
            payload={"proposal_id": proposal.id},
        )
    )

    summary = worker.run_once()
    completed = store.get_task(task.id)

    assert summary.succeeded == 1
    assert completed.status == "completed"
    assert completed.result["protection"]["approved"] is True
    assert store.get_proposal(proposal.id).protection.approved is True


def test_worker_can_generate_daily_review():
    store, agent_os, worker, _, _ = build_worker_context()
    store.save_account_state(
        AccountState(buying_power=25_000, cash=20_000, equity=30_000)
    )
    agent = agent_os.register_agent(
        Agent(name="daily-review-agent", role=AgentRole.MONITORING)
    )
    task = agent_os.create_task(
        AgentTask(
            agent_id=agent.id,
            kind="daily_review.generate",
            payload={"report_date": "2026-07-04", "notes": "operator close"},
        )
    )

    summary = worker.run_once()
    completed = store.get_task(task.id)

    assert summary.succeeded == 1
    assert completed.status == "completed"
    assert completed.result["report"]["report_date"] == "2026-07-04"
    assert completed.result["report"]["account_summary"]["equity"] == 30_000
    assert store.list_daily_reports(limit=1)[0].notes == "operator close"


def test_worker_can_propose_and_approve_parameter_change():
    store, agent_os, worker, _, _ = build_worker_context()
    agent = agent_os.register_agent(
        Agent(name="parameter-agent", role=AgentRole.QUANT_RESEARCH)
    )
    propose_task = agent_os.create_task(
        AgentTask(
            agent_id=agent.id,
            kind="parameters.propose_change",
            payload={
                "strategy_id": "long_momentum_v1",
                "proposed_parameters": {
                    "min_momentum": 0.02,
                    "max_volatility": 0.5,
                    "target_notional": 750,
                },
                "rationale": "holdout improved",
            },
        )
    )

    first_summary = worker.run_once()
    proposed = store.get_task(propose_task.id)
    approve_task = agent_os.create_task(
        AgentTask(
            agent_id=agent.id,
            kind="parameters.approve_change",
            payload={"change_id": proposed.result["change"]["id"]},
        )
    )
    second_summary = worker.run_once()
    approved = store.get_task(approve_task.id)

    assert first_summary.succeeded == 1
    assert second_summary.succeeded == 1
    assert proposed.result["change"]["status"] == "proposed"
    assert approved.result["change"]["status"] == "approved"
    assert approved.result["active_snapshot"]["parameters"]["target_notional"] == 750


def test_scheduled_reviews_and_monitor_are_proposal_only(monkeypatch):
    from trading_platform_api.ops.scheduler import Scheduler, ScheduleConfig, NEW_YORK

    store, _, worker, _, broker = build_worker_context()
    monkeypatch.setattr(
        "trading_platform_api.ops.worker.utc_now",
        lambda: datetime(2025, 3, 3, 9, 46, tzinfo=NEW_YORK),
    )
    from trading_platform_api.core.models import AutomationState

    monkeypatch.setattr(
        "trading_platform_api.ops.retrospective._explain", lambda *_: {}
    )
    store.save_automation(AutomationState(level="auto"))
    monkeypatch.setattr(
        "trading_platform_api.ops.discovery.utc_now",
        lambda: datetime(2025, 3, 3, 9, 46, tzinfo=NEW_YORK),
    )
    monkeypatch.setenv("TRADING_PLATFORM_DISCOVERY_MAX_SLOTS", "0")
    scheduler = Scheduler(store, ScheduleConfig())
    jobs = scheduler.tick(datetime(2025, 3, 3, 9, 45, tzinfo=NEW_YORK))
    jobs.extend(scheduler.tick(datetime(2025, 3, 8, 10, tzinfo=NEW_YORK)))
    assert {t.kind for t in jobs} >= {
        "credit.review_tiers",
        "retro.weekly",
        "broker.sync_orders",
        "execution.submit_approved",
    }
    assert worker.run_once(limit=20).failed == 0
    results = {t.kind: store.get_task(t.id).result for t in jobs}
    # Missing account data fails the prepare safety check before execute.
    assert "live_safety" in store.automation_state().breakers
    assert results["execution.submit_approved"] == {"skipped": "automation level"}
    assert results["broker.sync_orders"]["checked"] == 0
    assert results["credit.review_tiers"] == {"tiers": []}
    assert not broker.placed


def test_scheduled_order_audit_halts_and_opens_incident():
    from trading_platform_api.broker.halt import HaltGuard

    store, agent_os, worker, workflow, broker = build_worker_context()
    from trading_platform_api.core.models import AutomationState

    store.save_automation(AutomationState(level="auto"))
    agent = agent_os.register_agent(Agent(name="scheduler", role=AgentRole.MONITORING))
    broker.placed.append(
        {
            "id": "unexpected",
            "symbol": "AAPL",
            "side": "buy",
            "quantity": "1",
            "state": "confirmed",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
    )
    agent_os.create_task(AgentTask(agent_id=agent.id, kind="broker.audit_agent_orders"))
    assert worker.run_once().failed == 0
    assert HaltGuard(store).status()["halted"]
    assert store.automation_state().breakers == ["unknown_orders"]
    assert any(
        "unknown_agent_orders" in incident.fingerprint
        for incident in store.list_incidents()
    )
