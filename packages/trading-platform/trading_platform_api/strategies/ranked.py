"""Stored-data ranked momentum simulation and guarded monthly proposal preview."""

from collections import defaultdict
from datetime import timedelta
from math import isclose
from statistics import fmean

from .universe import STRATEGY, history, factors, orders, rebalance, previous
from .fills import adjusted, split
from .simulation import Book
from .validation import diagnostics, windows, require_proven
from .backtest import MomentumBacktestConfig, MomentumBacktestEngine
from ..core.models import BacktestRecord, OrderProposalCreate
from ..data.market_calendar import is_trading_day
from ..data.availability import bar_fields
from ..trading.mandate import simulation_policy


def _sessions(cfg):
    if cfg.start > cfg.end or (cfg.end - cfg.start).days > 36525:
        raise ValueError("invalid ranked date range")
    days = [
        cfg.start + timedelta(days=i) for i in range((cfg.end - cfg.start).days + 1)
    ]
    days = [d for d in days if is_trading_day(d)]
    if not days:
        raise ValueError("no trading sessions")
    return days


def _simulate(data, days, config, policy, *, review=None):  # noqa: PLR0913
    book = Book(config.starting_cash, config.costs, policy)
    changes = []
    for day in days:
        today = {s: series[day] for s, series in data.items() if day in series}
        if rebalance(day):
            rows = factors(data, day, config, policy)
            planned = orders(data, day, book, rows)
            if review:
                planned = review(day, planned, book)
            changes.append(
                {"date": day.isoformat(), "eligible": len(rows), "orders": planned}
            )
        else:
            planned = []
        book.start(today)
        for s, qty, price in planned:
            if s in today:
                ratio = split(today[s])
                book.execute(today[s], qty * ratio, price / ratio)
            else:
                book.missing.add(s)
        book.close(today)
    return book, changes


def _controls(store, data, cfg, days):
    # A current-name subset cannot certify historical membership. Require
    # dated evidence of a delisting and actual prior trading history.
    if cfg.symbols:
        return False
    # A lone delisted issue says nothing about the rest of the universe.
    # Require independent full-market membership snapshots for every signal.
    if not _coverage(store, data, days):
        return False
    for s in store.list_research_document_symbols("delisting"):
        if s not in data or s == "SPY":
            continue
        for doc in store.list_research_documents(s, "delisting"):
            stamp = doc.published_at.date()
            if (
                doc.availability_status == "verified"
                and days[0] <= stamp <= days[-1]
                and len(data[s]) >= 253
                and days[0] <= max(data[s]) <= stamp
            ):
                return True
    return False


def _coverage(store, data, days):
    import json

    pending = {previous(day) for day in days if rebalance(day)}
    for doc in store.list_research_documents("US", "universe_membership", limit=10000):
        d = doc.published_at.date()
        if d not in pending or doc.availability_status != "verified" or not doc.source:
            continue
        try:
            symbols = json.loads(doc.body)
        except ValueError:
            return False
        observed = {s for s, rows in data.items() if s != "SPY" and d in rows}
        if (
            not isinstance(symbols, list)
            or not symbols
            or not all(isinstance(x, str) for x in symbols)
            or set(symbols) != observed
        ):
            return False
        pending.remove(d)
    return not pending


def _benchmarks(data, days, cfg):
    spy = data.get("SPY", {})
    result = {"SPY": None, "long_momentum_v1": None}
    if all(day in spy for day in days):
        series = adjusted([spy[d] for d in days])
        result["SPY"] = 100 * (series[-1].close / series[0].open - 1)
    engine = MomentumBacktestEngine(
        MomentumBacktestConfig(starting_cash=cfg.starting_cash, costs=cfg.costs)
    )
    returns = []
    for s, rows in data.items():
        if s == "SPY":
            continue
        prefix = sorted(d for d in rows if d < days[0])[-20:]
        series = [rows[d] for d in prefix + days if d in rows]
        if len(series) > 20 and len(series) > len(prefix):
            book, _ = engine._simulate(series, 20, len(series))
            returns.append(book.metrics().return_pct)
    if returns:
        result["long_momentum_v1"] = fmean(returns)
    return result


def _legs(data, days, book):
    # Randomize execution dates without changing trade count, direction,
    # order within each symbol, split-adjusted quantity or total costs.
    grouped = defaultdict(list)
    for trade in book.trades:
        grouped[trade.symbol].append(trade)
    legs = []
    for s, trades in grouped.items():
        rows = [data[s][d] for d in days if d in data[s]]
        prices = [(b.timestamp.date(), b.open) for b in adjusted(rows) if b.volume > 0]
        quantities = []
        for t in trades:
            qty = t.quantity
            for b in rows:
                if b.timestamp > t.timestamp:
                    qty *= split(b)
            quantities.append(qty if t.side == "buy" else -qty)
        legs.append((prices, quantities, rows[-1].close))

    return legs


def _randomization(data, days, book):
    legs = _legs(data, days, book)

    def simulate(rng):
        # Keep trade counts and exit-before-entry ordering. Discard
        # underfunded paths, leaving the p-value undefined if too sparse.
        events = []
        for prices, qty, last in legs:
            indices = sorted(rng.sample(range(len(prices)), len(qty)))
            for q, i in zip(qty, indices, strict=True):
                d, price = prices[i]
                events.append((d, q > 0, q * price, q * (last - price)))
        cash = book.portfolio.starting_cash - book.cost
        pnl = -book.cost
        for _, _, value, gain in sorted(events):
            cash -= value
            if cash < 0:
                return None
            pnl += gain
        return pnl / book.portfolio.starting_cash

    return (book.metrics().return_pct / 100, simulate if legs else None)


def _validate(data, days, book, controlled):
    curve = book.portfolio.equity_curve
    folds = [
        {
            "train_end": days[a - 1].isoformat(),
            "test_start": days[a].isoformat(),
            "test_end": days[b - 1].isoformat(),
            "return": curve[b] / curve[a] - 1,
        }
        for a, b in windows(len(days))
    ]
    result = diagnostics(book.returns(), _randomization(data, days, book), folds)
    limitations = []
    if not controlled:
        limitations.append("survivorship: not controlled")
    if book.missing:
        limitations.append("missing prices: " + ", ".join(sorted(book.missing)))
    if book.closed < 2:
        limitations.append("insufficient completed positions")
    result.update(
        basis="daily_portfolio", round_trips=book.closed, limitations=limitations
    )
    return result


def backtest(store, cfg):
    days = _sessions(cfg)
    data = history(store, cfg, cfg.end)
    policy = simulation_policy()
    book, changes = _simulate(data, days, cfg, policy)
    controlled = _controls(store, data, cfg, days)
    validation = _validate(data, days, book, controlled)
    metrics = book.metrics().model_dump()
    metrics.update(
        benchmarks=_benchmarks(data, days, cfg),
        survivorship="controlled" if controlled else "not controlled",
    )
    record = store.save_backtest(
        BacktestRecord(
            strategy_id=STRATEGY,
            symbol="US",
            config=cfg.model_dump(mode="json"),
            metrics=metrics,
            validation=validation,
            availability=bar_fields(
                [b for rows in data.values() for b in rows.values()]
            ),
            result={
                "trades": [t.model_dump(mode="json") for t in book.trades],
                "rebalances": changes,
                "final_mark": {
                    "kind": "mark",
                    "day": days[-1].isoformat(),
                    "equity": book.equity,
                },
                "portfolio": book.portfolio.model_dump(mode="json"),
            },
        )
    )
    store.audit("backtest_recorded", strategy_id=STRATEGY, backtest_id=record.id)
    return record


def _portfolio(wf, cfg, policy, spec=None):
    from .paper import PaperPosition

    account = wf.store.get_account_state()
    if not account or account.equity <= 0:
        raise ValueError("sync the account before rebalancing")
    capital = spec.budget.capital(account.equity) if spec else account.equity
    book = Book(capital, cfg.costs, policy)
    from .sleeves import book as sleeves

    for pos in sleeves(wf.store).rows():
        if pos.strategy_id == (spec.strategy_id if spec else STRATEGY) and pos.quantity:
            book.portfolio.positions[pos.symbol] = PaperPosition(
                symbol=pos.symbol,
                quantity=pos.quantity,
                average_price=pos.average_price,
            )
    return book


def preview(wf, cfg, day):
    if not rebalance(day):
        raise ValueError("rebalance requires the first trading day of the month")
    data = history(wf.store, cfg, previous(day))
    policy = simulation_policy()
    rows = factors(data, day, cfg, policy)
    if not rows:
        raise ValueError("no eligible universe")
    from .registry import registry

    spec = registry(wf.store).entries[STRATEGY]
    book = _portfolio(wf, cfg, policy, spec if spec.mode in ("paper", "live") else None)
    return {
        "mode": "shadow",
        "date": day.isoformat(),
        "ranking": rows,
        "orders": orders(data, day, book, rows),
    }


def propose(wf, cfg, agent_id, backtest_id):
    from datetime import date
    from ..data.date_window import market_today

    if wf.broker.broker_name != "paper" or not wf.mandate.enabled:
        raise ValueError("ranked proposals require a mandated paper account")
    if cfg.costs != wf.broker.costs:
        raise ValueError("paper execution costs must match the backtest")
    wf.mandate.check_current()
    record = wf.store.get_backtest(backtest_id)
    if (
        not record
        or record.strategy_id != STRATEGY
        or any(
            record.config.get(k) != v for k, v in cfg.model_dump(mode="json").items()
        )
    ):
        raise ValueError("matching ranked backtest required")
    from .registry import registry

    spec = registry(wf.store).entries[STRATEGY]
    if spec.mode != "paper" or spec.backtest_id != record.id:
        raise ValueError("ranked registry approval required")
    require_proven(record)
    plan = preview(wf, cfg, date.fromisoformat(market_today()))
    with wf.mandate.reservation_lock():
        return _batch(wf, plan, agent_id, record)


def _owned(store, day):
    owned = defaultdict(float)
    for order in store.list_broker_orders(limit=100000):
        p = store.get_proposal(order.proposal_id)
        if not p or p.strategy_id != STRATEGY or not order.filled_quantity:
            continue
        stamp = order.raw.get("filled_date")
        if not stamp:
            raise ValueError("missing ranked fill date")
        qty = order.filled_quantity
        for b in store.list_price_bars(p.symbol, limit=None):
            if stamp < b.timestamp.date().isoformat() <= day:
                qty *= split(b)
        owned[p.symbol] += qty * (1 if p.side == "buy" else -1)
    return owned


def _batch(wf, plan, agent_id, record):
    prefix = f"Monthly ranked rebalance {plan['date']} "
    if any(
        p.strategy_id == STRATEGY and p.rationale.startswith(prefix)
        for p in wf.store.list_proposals(limit=None)
    ):
        raise ValueError("ranked rebalance already recorded")
    return [
        _save_ranked(
            wf,
            OrderProposalCreate(
                agent_id=agent_id,
                symbol=s,
                quantity=abs(q),
                side="buy" if q > 0 else "sell",
                limit_price=price,
                protection_plan={
                    "stop_loss_price": price * 0.97,
                    "take_profit_price": price * 1.06,
                }
                if q > 0
                else None,
                rationale=f"Monthly ranked rebalance {plan['date']} from {record.id}",
            ),
        )
        for s, q, price in plan["orders"]
    ]


def _save_ranked(wf, request):
    proposal = wf._prepare_proposal(request)
    proposal.strategy_id = STRATEGY
    return wf._save_proposal(proposal)
