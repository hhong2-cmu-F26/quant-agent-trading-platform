import pytest

from trading_platform_api.core.models import ResearchRun
from trading_platform_api.research.bridge.plan import (
    BridgeAction,
    BridgeConfig,
    OrderContext,
    plan_order,
)


def run_with(rating, status="completed", trader=None, target=None):
    decision = (
        None
        if rating is None
        else {"rating": rating, "executive_summary": "summary", "price_target": target}
    )
    return ResearchRun(
        symbol="AAPL",
        trade_date="2025-01-02",
        status=status,
        rating=rating or "REVIEW",
        portfolio_decision=decision,
        trader_proposal=trader,
    )


@pytest.mark.parametrize(
    "rating,held,action,qty",
    [
        ("Buy", 0, BridgeAction.BUY, 9),  # 1000 / 100.20
        ("Buy", 10, BridgeAction.BUY, 9),
        ("Overweight", 0, BridgeAction.BUY, 4),  # 500 / 100.20
        ("Hold", 10, BridgeAction.NONE, None),
        ("Underweight", 10, BridgeAction.SELL, 5),
        ("Sell", 10, BridgeAction.SELL, 10),
        ("Underweight", 0, BridgeAction.NONE, None),
        ("Sell", 0, BridgeAction.NONE, None),
        ("REVIEW", 10, BridgeAction.NONE, None),
        (None, 10, BridgeAction.NONE, None),
    ],
)
def test_rating_table(rating, held, action, qty):
    plan = plan_order(
        run_with(rating),
        OrderContext(agent_id="a", reference_price=100.0, position_quantity=held),
    )
    assert plan.action == action
    if qty is None:
        assert plan.request is None
    else:
        assert plan.request.quantity == qty
        assert plan.request.strategy_id == "llm_multi_agent_v1"
        assert plan.request.order_type == "limit"


def test_buy_limit_and_default_protection():
    plan = plan_order(
        run_with("Buy"), OrderContext(agent_id="a", reference_price=100.0)
    )
    assert plan.request.limit_price == 100.2
    assert plan.request.protection_plan.max_loss_pct == 5.0
    assert plan.request.protection_plan.stop_loss_price is None
    assert "[research_run" in plan.request.rationale


def test_trader_levels_used_only_when_sane():
    good = plan_order(
        run_with("Buy", trader={"entry_price": 99.5, "stop_loss": 95.0}, target=120),
        OrderContext(agent_id="a", reference_price=100.0),
    )
    assert good.request.limit_price == 99.5
    assert good.request.protection_plan.stop_loss_price == 95.0
    assert good.request.protection_plan.take_profit_price == 120.0

    bad = plan_order(
        run_with("Buy", trader={"entry_price": 150.0, "stop_loss": 50.0}),
        OrderContext(agent_id="a", reference_price=100.0),
    )
    assert bad.request.limit_price == 100.2
    assert bad.request.protection_plan.max_loss_pct == 5.0
    assert any("ignored" in n for n in bad.notes) and any(
        "unusable" in n for n in bad.notes
    )


def test_size_never_exceeds_buying_power_or_config():
    capped = plan_order(
        run_with("Buy"),
        OrderContext(agent_id="a", reference_price=100.0, buying_power=250.0),
    )
    assert capped.request.quantity == 2
    nothing = plan_order(
        run_with("Buy"),
        OrderContext(agent_id="a", reference_price=100.0, buying_power=50.0),
    )
    assert nothing.action == BridgeAction.NONE
    small = plan_order(
        run_with("Buy"),
        OrderContext(agent_id="a", reference_price=100.0),
        config=BridgeConfig(target_notional=2000),
    )
    assert small.request.quantity == 19


def test_incomplete_runs_and_bad_prices_make_no_order():
    assert (
        plan_order(
            run_with("Buy", status="failed"),
            OrderContext(agent_id="a", reference_price=100),
        ).action
        == BridgeAction.NONE
    )
    assert (
        plan_order(
            run_with("Buy"), OrderContext(agent_id="a", reference_price=None)
        ).action
        == BridgeAction.NONE
    )
    assert (
        plan_order(
            run_with("Buy"), OrderContext(agent_id="a", reference_price=float("nan"))
        ).action
        == BridgeAction.NONE
    )


def test_sell_limit_is_below_reference_and_one_share_is_not_trimmed():
    plan = plan_order(
        run_with("Sell"),
        OrderContext(agent_id="a", reference_price=100.0, position_quantity=3),
    )
    assert plan.request.limit_price == 99.8 and plan.request.side == "sell"
    assert (
        plan_order(
            run_with("Underweight"),
            OrderContext(agent_id="a", reference_price=100.0, position_quantity=1),
        ).action
        == BridgeAction.NONE
    )
