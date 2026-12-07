from test_research_service import make_service
from trading_platform_api.research.service import RunOptions
from trading_platform_api.core.models import AccountState, PortfolioPosition
from trading_platform_api.research.tools.portfolio_context import (
    render_portfolio_context,
)
from trading_platform_api.core.store import InMemoryStore


def test_never_synced_account_is_not_a_flat_book():
    assert render_portfolio_context(InMemoryStore(), "AAPL") == ""


def test_renders_held_position_cash_and_others():
    store = InMemoryStore()
    store.save_account_state(
        AccountState(buying_power=9_000, cash=8_000, equity=20_000)
    )
    store.save_position(PortfolioPosition(symbol="AAPL", quantity=3, average_price=150))
    store.save_position(PortfolioPosition(symbol="MSFT", quantity=2, average_price=300))
    text = render_portfolio_context(store, "aapl")
    assert "Current position in AAPL: 3 shares, average price 150.00" in text
    assert "Cash available: 8,000.00" in text and "MSFT 2" in text
    assert "No current position in TSLA" in render_portfolio_context(store, "TSLA")


def test_current_research_run_receives_synced_portfolio(monkeypatch):
    monkeypatch.setattr(
        "trading_platform_api.research.service.market_today", lambda: "2025-01-02"
    )
    store = InMemoryStore()
    store.save_account_state(AccountState(buying_power=5_000, cash=5_000, equity=5_000))
    service = make_service(store)
    run = service.analyze("AAPL", trade_date="2025-01-02")
    assert "No current position in AAPL" in run.portfolio_context
    trader_prompt = next(
        c["prompt"]
        for c in service.llms.quick.calls
        if c.get("schema") == "TraderProposal"
    )
    assert "Cash available: 5,000.00" in trader_prompt


def test_historical_research_only_uses_explicit_portfolio_context(monkeypatch):
    monkeypatch.setattr(
        "trading_platform_api.research.service.market_today", lambda: "2025-01-03"
    )
    store = InMemoryStore()
    store.save_account_state(AccountState(buying_power=5_000, cash=5_000, equity=5_000))
    service = make_service(store, use_memory=False)
    run = service.analyze("AAPL", "2025-01-02", RunOptions(analysts=["market"]))
    assert run.portfolio_context == ""
    trader_prompt = next(
        c["prompt"]
        for c in service.llms.quick.calls
        if c.get("schema") == "TraderProposal"
    )
    assert "Cash available: 5,000.00" not in trader_prompt

    explicit = service.analyze(
        "AAPL",
        "2025-01-02",
        RunOptions(analysts=["market"], portfolio_context="Snapshot for January 2"),
    )
    assert explicit.portfolio_context == "Snapshot for January 2"
