"""Candidate-only review and paired replay of frozen, same-session decisions."""

from datetime import date
from ..core.models import (
    EVAL_AGENT_PREFIX,
    LoopReport,
    OrderProposalCreate,
    BacktestRecord,
)
from ..research.service import RunOptions
from ..trading.mandate import simulation_policy
from . import ranked
from .batch import Intent
from .registry import RANKED, COMBINED, LLM
from .universe import UniverseConfig, RankedConfig, history, previous, factors, orders
from .validation import diagnostics, windows, proven


def verdict(run, side):
    if run.status != "completed" or not run.rating:
        raise ValueError("review incomplete")
    gate = run.evidence_gate or {}
    cited = (
        gate.get("passed")
        and not gate.get("reasons")
        and any(c.get("ok") and c.get("valid_evidence") for c in gate.get("claims", []))
    )
    opposing = run.rating.lower() in (
        ("sell", "underweight") if side == "buy" else ("buy", "overweight")
    )
    reason = (run.portfolio_decision or {}).get("executive_summary") or run.rating
    if opposing and not cited:
        return False, "Ignored unsupported veto"
    return bool(opposing), reason


def _decision(pipeline, item, day, analysts):
    o = item.order
    run = pipeline.research.analyze(
        o.symbol,
        day.isoformat(),
        RunOptions(
            agent_id=EVAL_AGENT_PREFIX + COMBINED,
            analysts=analysts or None,
            portfolio_context=f"Review this ranked candidate only: {o.side.value} {o.quantity} {o.symbol} at {o.limit_price}. Cite evidence for any opposing recommendation.",
            past_context="",
        ),
    )
    veto, reason = verdict(run, o.side)
    return dict(
        run=run.id,
        veto=veto,
        reason=reason,
        quantity=o.quantity if o.side == "buy" else -o.quantity,
        price=o.limit_price,
    )


def _candidate(spec, row, agent, day):
    s, q, price = row
    request = OrderProposalCreate(
        agent_id=agent,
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
        rationale=f"Monthly ranked rebalance {day} from {spec.backtest_id or RANKED}",
    )
    return Intent(spec, request)


def _config(wf, spec):
    if spec.mode == "shadow":
        return UniverseConfig(symbols=spec.universe)
    record = wf.store.get_backtest(spec.backtest_id) if spec.backtest_id else None
    if not record or record.strategy_id != spec.strategy_id:
        raise ValueError("missing registry evidence")
    cfg = UniverseConfig(
        **{k: v for k, v in record.config.items() if k in UniverseConfig().model_dump()}
    )
    if wf.broker.broker_name == "paper" and wf.broker.costs != cfg.costs:
        raise ValueError("paper costs differ from approved record")
    return cfg


def _shadow(wf, cfg, day, version):
    # Recover the hypothetical source holdings from prior sessions only.
    key = f"ranked_shadow_{version}"
    anchor = wf.store.loop_reports(key)
    if not anchor:
        account = wf.store.get_account_state()
        if not account or account.equity <= 0:
            raise ValueError("sync account before shadow simulation")
        wf.store.save_loop_report(
            key, LoopReport(day=day, data={"cash": account.equity})
        )
        anchor = wf.store.loop_reports(key)
    start = anchor[0].day
    if day <= start:
        return ranked.preview(wf, cfg, day)["orders"]
    config = RankedConfig(
        **cfg.model_dump(),
        starting_cash=anchor[0].data["cash"],
        start=start,
        end=previous(day),
    )
    policy = simulation_policy()
    data = history(wf.store, config, config.end)
    book, _ = ranked._simulate(data, ranked._sessions(config), config, policy)
    rows = factors(data, day, cfg, policy)
    if not rows:
        raise ValueError("no eligible universe")
    return orders(data, day, book, rows)


def _limits(wf, cfg, spec, day):
    if spec.mode == "shadow":
        return None
    policy = simulation_policy()
    data = history(wf.store, cfg, previous(day))
    book = ranked._portfolio(wf, cfg, policy, spec)
    rows = factors(data, day, cfg, policy)
    if not rows:
        raise ValueError("no eligible universe")
    return {s: q for s, q, _ in orders(data, day, book, rows)}


def _bounded(order, limits):
    if limits is None:
        return order
    delta = limits.get(order.symbol, 0)
    if not delta or (delta > 0) != (order.side == "buy"):
        return None
    return order.model_copy(update={"quantity": min(abs(delta), order.quantity)})


def candidates(pipeline, entries, day, agent):
    wf = pipeline.workflow
    source, combined = entries[RANKED], entries[COMBINED]
    cfg = _config(wf, source)
    planned = (
        _shadow(wf, cfg, day, source.version)
        if source.mode == "shadow"
        else ranked.preview(wf, cfg, day)["orders"]
    )
    items = [_candidate(source, row, agent, day) for row in planned]
    yield from items
    if combined.mode == "off" or entries[LLM].mode == "off":
        return
    if combined.mode != "shadow" and _config(wf, combined) != cfg:
        raise ValueError("reviewed and source configurations differ")
    limits = _limits(wf, cfg, combined, day)
    report = next(
        (r for r in wf.store.loop_reports("candidate_reviews") if r.day == day), None
    )
    if not report:
        report = LoopReport(day=day, data={})
    for item in items:
        o = item.order
        if o.symbol not in report.data:
            report.data[o.symbol] = _decision(
                pipeline, item, day, entries[LLM].analysts
            )
            wf.store.save_loop_report("candidate_reviews", report)
        d = report.data[o.symbol]
        if (d["quantity"], d["price"]) != (
            o.quantity if o.side == "buy" else -o.quantity,
            o.limit_price,
        ):
            raise ValueError("source changed since review")
        bounded = o if d["veto"] else _bounded(o, limits)
        if bounded:
            yield Intent(combined, bounded, d["run"], d["reason"], d["veto"])


def _comparison(days, base, book, limitations):
    diff = [b - a for a, b in zip(base.returns(), book.returns())]
    folds = [
        dict(
            train_end=days[a - 1].isoformat(),
            test_start=days[a].isoformat(),
            test_end=days[b - 1].isoformat(),
            **{"return": sum(diff[a:b])},
        )
        for a, b in windows(len(days))
    ]
    held = diff[len(days) // 4 :]
    result = diagnostics(
        held, (sum(held), lambda rng: sum(x * rng.choice((-1, 1)) for x in held)), folds
    )
    result.update(
        basis="daily_portfolio",
        round_trips=min(base.closed, book.closed),
        limitations=limitations,
    )
    return result


def _filter(source, reviews, missing):
    def review(day, _planned, book):
        result = []
        for s, q, price in source[day]:
            d = reviews.get(day, {}).get(s)
            if not d or (d["quantity"], d["price"]) != (q, price):
                missing.append([day.isoformat(), s])
                continue
            if d["veto"]:
                continue
            if q < 0:
                pos = book.portfolio.positions.get(s)
                q = max(q, -pos.quantity) if pos else 0
            if q:
                result.append((s, q, price))
        return result

    return review


def paired(store, cfg):
    days = ranked._sessions(cfg)
    data = history(store, cfg, cfg.end)
    policy = simulation_policy()
    base, changes = ranked._simulate(data, days, cfg, policy)
    source = {date.fromisoformat(c["date"]): c["orders"] for c in changes}
    reviews = {r.day: r.data for r in store.loop_reports("candidate_reviews")}
    missing = []

    review = _filter(source, reviews, missing)
    book, filtered = ranked._simulate(data, days, cfg, policy, review=review)
    controlled = ranked._controls(store, data, cfg, days)
    validation = ranked._validate(data, days, book, controlled)
    if missing or base.missing:
        validation["limitations"].append("incomplete paired observations")
    test = _comparison(days, base, book, validation["limitations"])
    validation.update(
        paired=test, paired_proven=proven(test) and book.equity > base.equity
    )
    metrics = book.metrics().model_dump()
    metrics.update(
        benchmarks={
            **ranked._benchmarks(data, days, cfg),
            RANKED: base.metrics().return_pct,
        },
        survivorship="controlled" if controlled else "not controlled",
    )
    record = BacktestRecord(
        strategy_id=COMBINED,
        symbol="US",
        config=cfg.model_dump(mode="json"),
        metrics=metrics,
        validation=validation,
        result=dict(
            rebalances=filtered,
            source=changes,
            missing_reviews=missing,
            trades=[t.model_dump(mode="json") for t in book.trades],
        ),
    )
    store.audit("backtest_recorded", strategy_id=COMBINED, backtest_id=record.id)
    return store.save_backtest(record)
