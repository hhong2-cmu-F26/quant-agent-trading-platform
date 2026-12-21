"""Regression tests for the fixes from the review of PRs 1 to 21."""

import asyncio
import os
import stat
from datetime import UTC, datetime

import pytest

from test_paper_broker import bar, order, place, run
from test_research_backtest import add_spy
from test_research_service import make_service
from trading_platform_api.broker import gateway as broker
from trading_platform_api.ops import worker_service
from trading_platform_api.broker.gateway import HTTPMCPTransport, MCPTransportError
from trading_platform_api.data import market_calendar
from trading_platform_api.broker.mcp.client import write_credentials
from trading_platform_api.core.models import (
    BACKTEST_AGENT_PREFIX,
    EvalRun,
    EvalRunStatus,
    OrderProposal,
    OrderSide,
    OrderType,
    PortfolioPosition,
    ProposalStatus,
    ProtectionPlan,
    ProtectiveOrder,
    ProtectiveOrderStatus,
    ResearchRun,
    ResearchRunStatus,
)
from trading_platform_api.broker.paper_broker import PaperGateway
from trading_platform_api.trading.protective_orders import (
    MAX_PROTECT_ATTEMPTS,
    SELL_CANCEL_REASON,
    ProtectiveOrderService,
)
from trading_platform_api.broker.gateway import MockRobinhoodGateway
from trading_platform_api.research.evals.backtest import (
    BacktestGrid,
    run_research_backtest,
)
from trading_platform_api.research.bridge.service import ResearchBridgeService
from trading_platform_api.research.llm.budget import budget_day, tokens_spent_today
from trading_platform_api.research.evals.golden_eval import beats_fixed
from trading_platform_api.core.store import InMemoryStore


# -- paper broker --------------------------------------------------------------------


@pytest.fixture
def paper(tmp_path):
    store = InMemoryStore()
    store.save_price_bars([bar(2, 100, 101, 99.5, 100)])
    today = {"value": "2025-01-03"}
    gateway = PaperGateway(
        store,
        tmp_path / "book.json",
        starting_cash=10_000,
        today=lambda: today["value"],
    )
    return store, gateway, today


def test_an_order_placed_after_its_days_bar_waits_for_the_next_session(paper):
    store, gateway, _ = paper
    store.save_price_bars(
        [bar(3, 99.5, 100, 98, 99)]
    )  # today's session is already stored
    proposal = place(gateway, order(limit=99.0))
    assert (
        run(gateway.get_equity_order(proposal)).status == "submitted"
    )  # not filled on a known bar
    store.save_price_bars([bar(6, 99.2, 99.6, 98.5, 99)])
    snapshot = run(gateway.get_equity_order(proposal))
    assert snapshot.status == "filled" and snapshot.average_fill_price == 99.0


def test_a_sell_never_fills_past_the_shares_held(paper):
    store, gateway, today = paper
    buy = place(gateway, order(qty=10, limit=101.0))
    store.save_price_bars([bar(3, 100, 101, 99, 100)])
    assert run(gateway.get_equity_order(buy)).status == "filled"

    today["value"] = "2025-01-06"
    first = place(gateway, order(side=OrderSide.SELL, qty=10, limit=99.0))
    second = OrderProposal(
        agent_id="a",
        symbol="AAPL",
        side=OrderSide.SELL,
        quantity=10,
        order_type=OrderType.LIMIT,
        limit_price=99.0,
    )
    second.execution = run(gateway.place_equity_order(second))
    store.save_price_bars([bar(6, 100, 101, 99, 100)])

    statuses = sorted(
        run(gateway.get_equity_order(p)).status.value for p in (first, second)
    )
    assert statuses == ["cancelled", "filled"]
    account = run(gateway.get_account())
    assert account.cash == pytest.approx(
        10_000 - 10 * 100 * 1.0005 + 10 * 100 * 0.9995
    )  # only ten shares sold
    assert run(gateway.get_positions()) == []


def test_the_book_is_locked_across_processes(paper, tmp_path):
    _, gateway, _ = paper
    place(gateway, order())
    assert (tmp_path / "book.json.lock").exists()


# -- protective exits -------------------------------------------------------------------


def filled_buy(
    store, plan=ProtectionPlan(stop_loss_price=95.0, take_profit_price=110.0)
):
    proposal = OrderProposal(
        agent_id="a",
        symbol="AAPL",
        side=OrderSide.BUY,
        quantity=3,
        order_type=OrderType.LIMIT,
        limit_price=100.0,
        protection_plan=plan,
    )
    proposal.status = ProposalStatus.FILLED
    store.add_proposal(proposal)
    return proposal


class NoQuoteBroker(MockRobinhoodGateway):
    def __init__(self):
        super().__init__()
        self.quotes_down = True

    async def get_equity_quotes(self, symbols):
        return [] if self.quotes_down else await super().get_equity_quotes(symbols)


def test_a_blocked_exit_is_placed_once_the_cause_clears():
    store, broker_ = InMemoryStore(), NoQuoteBroker()
    proposal = filled_buy(store)
    service = ProtectiveOrderService(store, broker_)

    first = asyncio.run(service.protect_filled())
    assert first["blocked"] and not first["placed"]
    assert (
        store.get_proposal(proposal.id).protective_order.status
        == ProtectiveOrderStatus.BLOCKED
    )

    broker_.quotes_down = False
    second = asyncio.run(service.protect_filled())
    assert second["placed"][0]["proposal_id"] == proposal.id
    order_ = store.get_proposal(proposal.id).protective_order
    assert order_.status == ProtectiveOrderStatus.ACTIVE and order_.raw["attempts"] == 2


def test_blocked_exits_stop_retrying_after_the_cap():
    store = InMemoryStore()
    proposal = filled_buy(store)
    proposal.protective_order = ProtectiveOrder(
        symbol="AAPL",
        quantity=3,
        take_profit_price=0,
        stop_loss_price=0,
        status=ProtectiveOrderStatus.BLOCKED,
        raw={"attempts": MAX_PROTECT_ATTEMPTS},
    )
    store.save_proposal(proposal)
    assert not ProtectiveOrderService(store, MockRobinhoodGateway()).needs_exit(
        store.get_proposal(proposal.id)
    )


def test_shares_left_after_a_partial_sell_are_protected_again():
    store = InMemoryStore()
    proposal = filled_buy(store)
    proposal.protective_order = ProtectiveOrder(
        symbol="AAPL",
        quantity=3,
        take_profit_price=110,
        stop_loss_price=95,
        status=ProtectiveOrderStatus.CANCELLED,
        reasons=[f"broker confirmed {SELL_CANCEL_REASON}"],
        updated_at=datetime(2025, 1, 2, tzinfo=UTC),
    )
    store.save_proposal(proposal)
    service = ProtectiveOrderService(store, MockRobinhoodGateway())

    # Not while the sell is still open.
    sell = OrderProposal(
        agent_id="a",
        symbol="AAPL",
        side=OrderSide.SELL,
        quantity=1,
        order_type=OrderType.LIMIT,
        limit_price=101.0,
        status=ProposalStatus.SUBMITTED,
    )
    store.add_proposal(sell)
    store.save_position(
        PortfolioPosition(
            symbol="AAPL", quantity=2, updated_at=datetime(2025, 1, 3, tzinfo=UTC)
        )
    )
    assert not service.needs_exit(store.get_proposal(proposal.id))

    sell.status = ProposalStatus.FILLED
    store.save_proposal(sell)
    assert service.needs_exit(store.get_proposal(proposal.id))
    order_ = asyncio.run(service.protect(store.get_proposal(proposal.id)))
    assert order_.status == ProtectiveOrderStatus.ACTIVE and order_.quantity == 2
    assert order_.raw["ref_id"] == f"oco_{proposal.id}_2"

    # Nothing left after a full sell.
    store.save_position(
        PortfolioPosition(
            symbol="AAPL", quantity=0, updated_at=datetime(2025, 1, 4, tzinfo=UTC)
        )
    )
    cancelled = store.get_proposal(proposal.id)
    cancelled.protective_order.status = ProtectiveOrderStatus.CANCELLED
    cancelled.protective_order.reasons = [f"broker confirmed {SELL_CANCEL_REASON}"]
    cancelled.protective_order.updated_at = datetime(2025, 1, 3, 12, tzinfo=UTC)
    store.save_proposal(cancelled)
    assert not service.needs_exit(store.get_proposal(proposal.id))


# -- research backtests ------------------------------------------------------------------


def test_backtest_lessons_stay_inside_their_backtest():
    store = InMemoryStore()
    service = make_service(store)
    add_spy(store)
    record = run_research_backtest(
        service, BacktestGrid(["aapl"], "2024-12-02", "2024-12-13", every_n_days=7)
    )
    assert record.metrics["decision_count"] == 2

    assert (
        service.memory.past_context("AAPL", as_of="2025-01-31") == ""
    )  # a live run sees none
    tag = f"{BACKTEST_AGENT_PREFIX}{record.id}"
    assert "Past analyses of AAPL" in service.memory.past_context(
        "AAPL", as_of="2025-01-31", agent_id=tag
    )

    run_id = record.result["research_run_ids"][0]
    bridge = ResearchBridgeService.__new__(
        ResearchBridgeService
    )  # the check runs before the workflow
    bridge.store = store
    with pytest.raises(ValueError, match="backtest run can't be proposed"):
        bridge.propose(run_id)


def test_backtest_counts_cells_that_did_not_complete(monkeypatch):
    store = InMemoryStore()
    service = make_service(store)
    add_spy(store)
    real = service.analyze

    def stopped(symbol, trade_date=None, options=None):
        run_ = real(symbol, trade_date, options)
        if trade_date == "2024-12-09":
            run_.status = ResearchRunStatus.FAILED
            run_.error = "evidence gate held the run"
            store.save_research_run(run_)
        return run_

    monkeypatch.setattr(service, "analyze", stopped)
    record = run_research_backtest(
        service, BacktestGrid(["aapl"], "2024-12-02", "2024-12-13", every_n_days=7)
    )
    assert record.metrics["failed_count"] == 1
    assert record.result["failures"][0]["error"] == "evidence gate held the run"


# -- budgets --------------------------------------------------------------------------------


def test_the_budget_day_is_the_market_date():
    # 01:30 UTC on 3 March is still 2 March in New York.
    assert budget_day(datetime(2025, 3, 3, 1, 30, tzinfo=UTC)) == "2025-03-02"
    store = InMemoryStore()
    store.save_research_run(
        ResearchRun(
            symbol="AAPL",
            trade_date="2025-03-02",
            status=ResearchRunStatus.COMPLETED,
            created_at=datetime(2025, 3, 3, 1, 30, tzinfo=UTC),
            usage={"total_tokens": 500},
        )
    )
    assert tokens_spent_today(store, "2025-03-02") == 500
    assert tokens_spent_today(store, "2025-03-03") == 0


# -- golden eval comparison ----------------------------------------------------------------


def eval_run(**metrics):
    return EvalRun(case_ids=["a", "b"], status=EvalRunStatus.COMPLETED, metrics=metrics)


def test_beats_fixed_needs_both_evals_complete_and_as_many_calls():
    good = dict(
        mean_directional_alpha=0.01,
        hit_rate=0.5,
        gate_pass_rate=1.0,
        directional_count=2,
    )
    base_with_failures = eval_run(**good, failed_count=1)
    better = eval_run(**{**good, "mean_directional_alpha": 0.02})
    assert "failed case" in beats_fixed(base_with_failures, better)[1]
    fewer_calls = eval_run(
        **{**good, "mean_directional_alpha": 0.05, "directional_count": 1}
    )
    assert (
        "fewer than the fixed graph's" in beats_fixed(eval_run(**good), fewer_calls)[1]
    )
    assert beats_fixed(eval_run(**good), better)[0]


# -- scheduler, calendar and worker ---------------------------------------------------------


def test_a_bad_closed_date_is_skipped_not_raised(monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_MARKET_CLOSED_DATES", "2025-13-01, 2025-03-04")
    assert market_calendar.extra_closures() == {datetime(2025, 3, 4).date()}


def test_a_scheduler_error_does_not_stop_the_worker():
    class Boom:
        def tick(self):
            raise RuntimeError("store locked")

    class Worker:
        store = InMemoryStore()

        def run_once(self, limit):
            return worker_service.TaskRunSummary(processed=0, succeeded=0, failed=0)

    service = worker_service.WorkerService(
        Worker(),
        worker_service.WorkerServiceConfig(max_iterations=2, idle_sleep=False),
        scheduler=Boom(),
    )
    assert service.run().iterations == 2


# -- broker MCP ---------------------------------------------------------------------------------


def test_a_session_that_expires_twice_raises_a_transport_error(monkeypatch):
    transport = HTTPMCPTransport("https://broker.test/mcp")
    transport._initialized = True
    monkeypatch.setattr(transport, "_initialize", lambda: None)

    def expired(payload, expect_reply=True):
        raise broker._SessionExpired()

    monkeypatch.setattr(transport, "_exchange", expired)
    with pytest.raises(MCPTransportError, match="expired again"):
        transport._post_json({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_credentials_are_written_owner_only(tmp_path):
    path = tmp_path / "creds.json"
    write_credentials(path, {"refresh_token": "rt", "client_id": "c"})
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
