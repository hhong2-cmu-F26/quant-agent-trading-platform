from datetime import UTC, datetime, timedelta

from test_research_graph import scripted_pair
from trading_platform_api.data.ingestion import BarIngestionService
from trading_platform_api.data.router import OHLCVRouter
from trading_platform_api.core.market_data import PriceBar
from trading_platform_api.core.models import ResearchRun
from trading_platform_api.research.tools.market_tools import MarketDataToolkit
from trading_platform_api.research.memory.decisions import DecisionMemory, Reflector
from trading_platform_api.research.llm.scripted import ScriptedChatModel
from trading_platform_api.core.store import InMemoryStore


class NoVendor:
    name = "none"

    def fetch_bars(self, symbol, start, end):
        from trading_platform_api.data.errors import NoMarketDataError

        raise NoMarketDataError(symbol)


def seed(store, symbol, start, closes):
    store.save_price_bars(
        [
            PriceBar(
                symbol=symbol,
                timestamp=start + timedelta(days=i),
                open=c,
                high=c,
                low=c,
                close=c,
            )
            for i, c in enumerate(closes)
        ]
    )


def make_memory(store):
    toolkit = MarketDataToolkit(
        store, BarIngestionService(store, OHLCVRouter([NoVendor()]))
    )
    reflector = Reflector(
        ScriptedChatModel(responder=lambda m, t: "Lesson: momentum held.")
    )
    return DecisionMemory(store, toolkit, lambda: reflector)


def completed_run(store, symbol="AAPL", trade_date="2025-01-02", rating="Buy"):
    return store.save_research_run(
        ResearchRun(
            symbol=symbol,
            trade_date=trade_date,
            status="completed",
            rating=rating,
            final_decision=f"Rating: {rating}",
        )
    )


def test_settles_once_window_has_traded_and_computes_alpha():
    store = InMemoryStore()
    start = datetime(2025, 1, 2, tzinfo=UTC)
    # The trade date's own close (90) is not the entry: a run dated 2025-01-02 may
    # read news published after that close, so it enters at the next one (100).
    seed(store, "AAPL", start, [90, 100, 101, 102, 103, 104, 110, 111])
    seed(
        store,
        "SPY",
        start - timedelta(days=2),
        [500, 500, 500, 500, 505, 505, 505, 505, 505, 510],
    )
    run = completed_run(store)
    memory = make_memory(store)

    outcomes = memory.settle_pending()
    assert len(outcomes) == 1
    o = outcomes[0]
    assert round(o.raw_return, 4) == 0.10 and round(o.benchmark_return, 4) == 0.01
    assert (
        o.resolution_date == "2025-01-08" and o.reflection == "Lesson: momentum held."
    )
    assert memory.settle_pending() == []
    assert store.get_decision_outcome(run.id).alpha_return == o.alpha_return


def test_a_run_finished_before_the_close_enters_at_the_trade_date_close():
    """The pre-open cycle read nothing published after the close; its order traded
    on the trade date, so that session's close is its entry."""
    store = InMemoryStore()
    start = datetime(2025, 1, 2, tzinfo=UTC)
    seed(store, "AAPL", start, [100, 101, 102, 103, 104, 110, 111])
    seed(store, "SPY", start - timedelta(days=3), [500] * 12)
    run = completed_run(store)
    # 09:20 New York on the trade date.
    store.save_research_run(
        run.model_copy(
            update={"completed_at": datetime(2025, 1, 2, 14, 20, tzinfo=UTC)}
        )
    )
    (o,) = make_memory(store).settle_pending()
    assert o.entry_date == "2025-01-02" and o.resolution_date == "2025-01-07"
    assert round(o.raw_return, 4) == 0.10


def test_a_run_finished_after_the_close_enters_at_the_next_close():
    store = InMemoryStore()
    start = datetime(2025, 1, 2, tzinfo=UTC)
    seed(store, "AAPL", start, [90, 100, 101, 102, 103, 104, 110])
    seed(store, "SPY", start - timedelta(days=3), [500] * 12)
    run = completed_run(store)
    # 16:30 New York: news after the close was readable.
    store.save_research_run(
        run.model_copy(
            update={"completed_at": datetime(2025, 1, 2, 21, 30, tzinfo=UTC)}
        )
    )
    (o,) = make_memory(store).settle_pending()
    assert o.entry_date == "2025-01-03" and round(o.raw_return, 4) == 0.10


def test_window_needs_sessions_after_the_trade_date():
    """Bars through the trade date plus holding_days are one session short."""
    store = InMemoryStore()
    start = datetime(2025, 1, 2, tzinfo=UTC)
    seed(store, "AAPL", start, [100, 101, 102, 103, 104, 110])
    seed(store, "SPY", start - timedelta(days=3), [500] * 12)
    completed_run(store)
    assert make_memory(store).settle_pending() == []


def test_unsettled_window_and_review_runs_stay_pending():
    store = InMemoryStore()
    seed(store, "AAPL", datetime(2025, 1, 2, tzinfo=UTC), [100, 101, 102])
    completed_run(store)
    completed_run(store, symbol="MSFT", rating="REVIEW")
    memory = make_memory(store)
    assert memory.settle_pending() == []
    assert [r.symbol for r in memory.pending_runs()] == ["AAPL"]


def test_past_context_is_point_in_time():
    store = InMemoryStore()
    start = datetime(2025, 1, 2, tzinfo=UTC)
    seed(store, "AAPL", start, [90, 100, 101, 102, 103, 104, 110])
    seed(store, "SPY", start - timedelta(days=3), [500] * 12)
    completed_run(store)
    memory = make_memory(store)
    memory.settle_pending()
    assert memory.past_context("AAPL", as_of="2025-01-07") == ""
    text = memory.past_context("AAPL", as_of="2025-01-08")
    assert "Past analyses of AAPL" in text and "alpha +10.0%" in text
    assert "cross-ticker" in memory.past_context("MSFT", as_of="2025-02-01")


def test_research_run_receives_lessons(tmp_path):
    from test_research_service import make_service

    store = InMemoryStore()
    service = make_service(
        store, ingestion=BarIngestionService(store, OHLCVRouter([NoVendor()]))
    )
    from trading_platform_api.core.models import DecisionOutcome

    store.save_decision_outcome(
        DecisionOutcome(
            research_run_id="r0",
            symbol="AAPL",
            trade_date="2024-12-01",
            rating="Buy",
            benchmark="SPY",
            holding_days=5,
            raw_return=0.05,
            benchmark_return=0.01,
            alpha_return=0.04,
            resolution_date="2024-12-06",
            reflection="Earlier lesson.",
        )
    )
    run = service.analyze("AAPL", trade_date="2025-01-02")
    assert "Earlier lesson." in run.past_context
    pm_prompt = next(
        c["prompt"]
        for c in service.llms.deep.calls
        if c.get("schema") == "PortfolioDecision"
    )
    assert "Earlier lesson." in pm_prompt


def test_benchmark_follows_the_exchange_suffix(monkeypatch):
    from trading_platform_api.research.memory.decisions import resolve_benchmark

    monkeypatch.delenv("TRADING_PLATFORM_BENCHMARK", raising=False)
    assert resolve_benchmark("AAPL") == "SPY"
    assert resolve_benchmark("BRK.B") == "SPY"
    assert resolve_benchmark("7203.T") == "^N225"
    assert resolve_benchmark("130A.T") == "^N225"
    assert resolve_benchmark("ABC.T") == "SPY"  # a US share class, not Tokyo
    assert (
        resolve_benchmark("2330.TW") == "^TWII"
        and resolve_benchmark("6488.TWO") == "^TWII"
    )
    assert resolve_benchmark("SHOP.TO") == "^GSPTSE"
    assert resolve_benchmark("SHOP.TO", explicit="qqq") == "QQQ"
    monkeypatch.setenv("TRADING_PLATFORM_BENCHMARK", "IWM")
    assert resolve_benchmark("7203.T") == "IWM"
