"""Collect a market session before saving proposals. A proposed exit is never spendable cash."""

from dataclasses import dataclass, field
from datetime import date, datetime, time, UTC
from ..core.models import OrderProposalCreate, ObservationRecord
from ..core.market_data import FeatureEngine
from ..ops.observations import ObservationService
from .registry import registry, StrategySpec, LLM, LONG, RANKED, COMBINED
from .universe import rebalance, previous
from .momentum import MomentumStrategy, MomentumStrategyConfig
from .parameter_governance import ParameterGovernanceService


@dataclass
class Intent:
    spec: StrategySpec
    order: OrderProposalCreate
    run: str | None = None
    reason: str = ""
    veto: bool = False
    result: dict = field(default_factory=dict)


def due(spec, day):
    return spec.mode != "off" and (
        spec.schedule == "pre_open"
        or (spec.schedule == "monthly_first_session" and rebalance(day))
    )


def observe(store, i, day):
    o = i.order
    return ObservationService(store).record(
        ObservationRecord(
            symbol=o.symbol,
            strategy_id=i.spec.strategy_id,
            trigger_kind="veto" if i.veto else "shadow",
            rationale=i.reason or o.rationale,
            evidence=dict(
                day=day,
                side=o.side.value,
                quantity=o.quantity,
                limit_price=o.limit_price,
                run_id=i.run,
            ),
        )
    )


def _momentum(store, spec, day, agent):
    snapshot = ParameterGovernanceService(store).active_snapshot(LONG)
    params = dict(snapshot.parameters) if snapshot else {}
    lookback = int(params.pop("lookback", 20))
    model = MomentumStrategy(MomentumStrategyConfig(strategy_id=LONG, **params))
    cutoff = datetime.combine(previous(day), time.max, UTC)
    for s in sorted(set(spec.universe)):
        bars = store.list_price_bars(s, limit=max(200, lookback + 1), as_of=cutoff)
        if not bars or bars[-1].timestamp.date() != cutoff.date():
            continue
        features = FeatureEngine().build_snapshot(bars, lookback=lookback)
        if order := model.propose(agent, features):
            yield Intent(spec, order)


def _capacity(wf, i, claims):
    from .sleeves import _pending
    from types import SimpleNamespace

    o = i.order
    if o.side != "buy":
        return
    account = wf.store.get_account_state()
    pos = wf.store.get_position(o.symbol)
    limits = wf.risk.limits
    held = pos.quantity * pos.average_price if pos else 0
    cap = limits.max_symbol_position_notional
    if account:
        cap = min(cap, account.equity * limits.max_symbol_equity_pct / 100)
    pending = [
        (p.symbol, q * (p.limit_price or float("inf")))
        for p, q in _pending(wf.store, SimpleNamespace(id=None))
        if p.side == "buy"
    ]
    claims = [
        (s, v)
        for pid, s, v in claims
        if (p := wf.store.get_proposal(pid))
        and not p.execution
        and not p.dispatch_reserved_at
    ]
    amount = o.quantity * (o.limit_price or 0)
    if held + amount + sum(v for s, v in claims + pending if s == o.symbol) > cap:
        raise ValueError("account symbol cap exceeded")
    if account and amount + sum(v for _, v in claims + pending) > min(
        account.cash, account.buying_power
    ):
        raise ValueError("account cash cap exceeded")


def _record(wf, i, crosses):
    if i.spec.strategy_id == LLM:
        return wf.record_research_plan(i.run, i.order, i.reason, crosses=crosses)
    proposal = wf._prepare_proposal(i.order)
    proposal.strategy_id = i.spec.strategy_id
    proposal.cross_strategies = crosses
    proposal.research_run_id = i.run
    if i.spec.strategy_id in (RANKED, COMBINED) and any(
        p.strategy_id == proposal.strategy_id
        and p.symbol == proposal.symbol
        and p.rationale.split(" from ")[0] == proposal.rationale.split(" from ")[0]
        for p in wf.store.list_proposals(limit=None)
    ):
        raise ValueError("rebalance already recorded")
    return wf._save_proposal(proposal).id, True


def _process(pipeline, i, context):
    active, claims, day = context
    wf = pipeline.workflow
    out = i.result
    sid = i.spec.strategy_id
    o = i.order
    out.update(strategy_id=sid, symbol=o.symbol, action=o.side.value)
    if i.spec.mode == "shadow" or i.veto:
        out.update(action=observe(wf.store, i, day).trigger_kind, reason=i.reason)
        return
    crosses = sorted(
        {
            j.spec.strategy_id
            for j in active
            if j.order.symbol == o.symbol and j.order.side != o.side
        }
    )
    with wf.mandate.reservation_lock():
        if registry(wf.store).entries[sid] != i.spec:
            raise ValueError("strategy changed during planning")
        _capacity(wf, i, claims)
        pid, fresh = _record(wf, i, crosses)
    out.update(proposal_id=pid, cross_strategies=crosses)
    if fresh:
        out["gates"] = pipeline._review(pid)
        if o.side == "buy" and out["gates"].get("stopped_at") in (None, "policy"):
            claims.append((pid, o.symbol, o.quantity * o.limit_price))


def process(pipeline, intents, day):
    active = [i for i in intents if i.spec.mode in ("paper", "live") and not i.veto]
    claims = []
    results = []
    for i in sorted(
        intents,
        key=lambda i: (
            i.order.side == "buy",
            -i.spec.priority,
            i.spec.strategy_id,
            i.order.symbol,
        ),
    ):
        try:
            _process(pipeline, i, (active, claims, day))
        except Exception as exc:  # noqa: BLE001 - isolate a refused proposal
            i.result.update(
                error=f"proposal review failed: {type(exc).__name__}: {exc}"
            )
            pipeline.store.audit(
                "intent_refused",
                strategy_id=i.spec.strategy_id,
                symbol=i.order.symbol,
                reason=str(exc),
            )
        results.append(i.result)
    return results


def cycle(pipeline, symbols, agent, session):
    from .reviewed import candidates

    entries = registry(pipeline.store).entries
    day = date.fromisoformat(session[0])
    intents = []
    results = []
    if entries[LLM].mode != "off":
        for symbol in symbols:
            planned = []
            result = pipeline._symbol(symbol, agent, session, planned)
            if planned:
                intents.extend(planned)
            else:
                results.append(result)
    if pipeline.config.registry_cycle:
        for sid, generate in [
            (LONG, lambda: _momentum(pipeline.store, entries[LONG], day, agent)),
            (RANKED, lambda: candidates(pipeline, entries, day, agent)),
        ]:
            if due(entries[sid], day):
                try:
                    intents.extend(generate())
                except Exception as exc:  # noqa: BLE001 - keep independent strategies running
                    results.append(dict(strategy_id=sid, symbol="US", error=str(exc)))
    return results + process(pipeline, intents, session[0])
