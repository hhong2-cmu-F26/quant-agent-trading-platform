"""Versioned strategy controls. Registry changes share parameter governance and dispatch locks."""

import os
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field
from ..core.models import StrategyParameterChange, utc_now, PaperPermission
from .parameter_governance import ParameterGovernanceService
from .universe import STRATEGY as RANKED
from .validation import require_proven

LLM = "llm_multi_agent_v1"
LONG = "long_momentum_v1"
COMBINED = "ranked_momentum_llm_review_v1"
MODES = ("off", "shadow", "paper", "live")
Mode = Literal["off", "shadow", "paper", "live"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class MarketSpec(Strict):
    market: str
    calendar: str
    currency: str
    benchmark: str
    broker_gateway: str
    rules: list[str] = Field(default_factory=list)


class Budget(Strict):
    fraction: float = Field(default=0, ge=0, le=1)
    fixed: float = Field(default=0, ge=0)
    max_symbol_notional: float = Field(default=5000, ge=0)
    max_positions: int = Field(default=50, ge=0)
    max_order_notional: float = Field(default=1000, ge=0, le=1000)

    def capital(self, equity):
        return self.fraction * equity + self.fixed


class StrategySpec(Strict):
    strategy_id: str
    market: str = "us_equity"
    kind: Literal["quant", "agentic", "combined"] = "quant"
    mode: Mode = "shadow"
    schedule: Literal["manual", "pre_open", "monthly_first_session"] = (
        "monthly_first_session"
    )
    universe: list[str] = Field(default_factory=list)
    analysts: list[str] = Field(default_factory=list)
    budget: Budget = Field(default_factory=Budget)
    priority: int = 0
    parameters: str | None = None
    candidate_source: str | None = None
    reviewer: str | None = None
    backtest_id: str | None = None
    version: int = 0


class Registry(Strict):
    entries: dict[str, StrategySpec]
    changes: list[dict] = Field(default_factory=list)


def markets(broker):
    return [
        MarketSpec(
            market="us_equity",
            calendar="NYSE",
            currency="USD",
            benchmark="SPY",
            broker_gateway=broker,
        ),
        MarketSpec(
            market="cn_equity",
            calendar="SSE/SZSE",
            currency="CNY",
            benchmark="CSI300",
            broker_gateway="disabled",
            rules=["100-share lots", "T+1", "price limits", "stamp duty"],
        ),
    ]


def _seed(broker):
    from ..ops.scheduler import ScheduleConfig

    cfg = ScheduleConfig.from_env()
    mode = "live" if broker == "robinhood_mcp" else "paper"
    watch = list(cfg.watchlist)
    entries = [
        StrategySpec(
            strategy_id=LLM,
            kind="agentic",
            mode=mode,
            schedule="pre_open",
            universe=watch,
            analysts=list(cfg.analysts or ()),
            budget=Budget(fraction=0.5),
            priority=20,
        ),
        StrategySpec(
            strategy_id=LONG,
            mode=mode,
            schedule="manual",
            universe=watch,
            budget=Budget(fraction=0.5),
            priority=10,
        ),
        StrategySpec(strategy_id=RANKED, priority=5),
        StrategySpec(
            strategy_id=COMBINED, kind="combined", candidate_source=RANKED, reviewer=LLM
        ),
    ]
    return Registry(entries={e.strategy_id: e for e in entries})


def registry(store, broker=None):
    state = store.registry()
    if state is None:
        initial = _seed(broker or os.getenv("TRADING_PLATFORM_BROKER_GATEWAY", "mock"))
        if store.seed_registry(initial):
            store.audit(
                "registry_seeded", entries=initial.model_dump(mode="json")["entries"]
            )
        state = store.registry()
    return state.model_copy(deep=True)


def overrides(state):
    from ..ops.scheduler import ScheduleConfig

    cfg = ScheduleConfig.from_env()
    llm = state.entries[LLM]
    return [
        name
        for name, env, actual in [
            ("TRADING_PLATFORM_WATCHLIST", cfg.watchlist, llm.universe),
            ("TRADING_PLATFORM_ANALYSTS", cfg.analysts, llm.analysts),
        ]
        if name in os.environ and list(env or ()) != actual
    ]


class Change(Strict):
    version: int | None = None
    mode: Mode | None = None
    budget: Budget | None = None
    priority: int | None = None
    universe: list[str] | None = None
    analysts: list[str] | None = None
    schedule: Literal["manual", "pre_open", "monthly_first_session"] | None = None
    backtest_id: str | None = None
    approved_by: str | None = Field(default=None, max_length=128, pattern=r"\S")
    auto_approve: bool | None = Field(default=None, strict=True)


def check_total(entries, equity):
    budgets = [e.budget for e in entries.values()]
    if any(b.fraction and b.fixed for b in budgets):
        raise ValueError("choose a fixed amount or a fraction")
    fixed = sum(b.fixed for b in budgets)
    fraction = sum(b.fraction for b in budgets)
    if fraction > 1 or (
        fixed and (not equity or fixed > equity * (1 - fraction) + 1e-8)
    ):
        raise ValueError("strategy budgets exceed market equity")


def _target(entry, body):
    if body.version is not None and entry.version != body.version:
        raise ValueError("stale registry change")
    data = body.model_dump(exclude_none=True, exclude={"approved_by", "auto_approve"})
    new = StrategySpec.model_validate(
        {**entry.model_dump(), **data, "version": entry.version + 1}
    )
    if (
        new.strategy_id in (RANKED, COMBINED)
        and new.schedule != "monthly_first_session"
    ):
        raise ValueError("ranked schedules must remain monthly")
    if new.strategy_id == LLM and new.schedule != "pre_open":
        raise ValueError("research uses the pre-open schedule")
    if new.strategy_id == COMBINED and body.universe is not None:
        raise ValueError("combined strategy inherits the ranked universe")
    if new.strategy_id != LLM and body.analysts is not None:
        raise ValueError("only the reviewer has analysts")
    return new


def _promotion(wf, old, new):
    if new.mode in ("off", "shadow") or (
        MODES.index(new.mode) <= MODES.index(old.mode)
        and new.backtest_id == old.backtest_id
        and (new.strategy_id not in (RANKED, COMBINED) or new.universe == old.universe)
    ):
        return
    record = wf.store.get_backtest(new.backtest_id) if new.backtest_id else None
    if not record or record.strategy_id != new.strategy_id:
        raise ValueError("promotion requires a matching proven backtest")
    require_proven(record)
    if new.strategy_id in (RANKED, COMBINED):
        if new.universe != record.config.get("symbols", []):
            raise ValueError("approved universe must match the backtest")
        spy = record.metrics.get("benchmarks", {}).get("SPY")
        if (
            spy is None
            or record.metrics.get("return_pct", 0) <= spy
            or record.metrics.get("survivorship") != "controlled"
        ):
            raise ValueError(
                "ranked promotion requires controlled coverage and outperformance versus SPY"
            )
        if new.strategy_id == COMBINED and not record.validation.get("paired_proven"):
            raise ValueError("combined strategy must beat its source out of sample")
    if new.mode == "live":
        if not wf.mandate.live:
            raise ValueError("live consent required")
        wf.mandate.check_current()
    elif wf.broker.broker_name != "paper":
        raise ValueError("paper gateway required")


def _apply(wf, state, new, actor, change_id=None):  # noqa: PLR0913
    old = state.entries[new.strategy_id]
    state.entries[new.strategy_id] = new
    if new.budget.fraction > old.budget.fraction or new.budget.fixed > old.budget.fixed:
        account = wf.store.get_account_state()
        check_total(state.entries, account.equity if account else 0)
    if state.entries[RANKED].mode == "off" or state.entries[LLM].mode == "off":
        if new.strategy_id == COMBINED and new.mode != "off":
            raise ValueError("combined strategy requires both source and reviewer")
    event = dict(
        actor=actor,
        change_id=change_id,
        at=utc_now().isoformat(),
        before=old.model_dump(),
        after=new.model_dump(),
    )
    state.changes.append(event)
    wf.store.save_registry(state)
    wf.store.audit("registry_changed", **event)
    if new.strategy_id == LLM and new.mode != "paper":
        wf.store.save_paper_permission(PaperPermission())
    return new


def request_change(wf, sid, body, actor):
    with wf.mandate.reservation_lock():
        state = registry(wf.store, wf.broker.broker_name)
        old = state.entries.get(sid)
        if not old:
            raise ValueError("unknown strategy")
        new = _target(old, body)
        if body.auto_approve is not None:
            return _permission(wf, old, new, body, actor)
        lower = MODES.index(new.mode) <= MODES.index(old.mode) and all(
            value <= old.budget.model_dump()[key]
            for key, value in new.budget.model_dump().items()
        )
        if lower and body.model_fields_set <= {
            "mode",
            "budget",
            "approved_by",
            "version",
        }:
            return _apply(wf, state, new, actor)
        return ParameterGovernanceService(wf.store).propose(
            StrategyParameterChange(
                strategy_id="registry/" + sid,
                proposed_parameters=new.model_dump(),
                proposed_by=actor,
                rationale="registry update",
                evidence={"version": old.version},
            ),
            registry=True,
        )


def _permission(wf, old, new, body, actor):  # noqa: PLR0913
    if (
        old.strategy_id != LLM
        or old.mode != "paper"
        or new.mode != "paper"
        or wf.broker.broker_name != "paper"
        or not body.approved_by
    ):
        raise ValueError("named approval and an active paper strategy required")
    if body.model_fields_set - {"mode", "auto_approve", "approved_by"}:
        raise ValueError("request other changes separately")
    entry = PaperPermission(
        mode="paper", auto_approve=body.auto_approve, approved_by=body.approved_by
    )
    wf.store.save_paper_permission(entry)
    wf.store.audit(
        "paper_permission_requested", actor=actor, **entry.model_dump(mode="json")
    )
    return entry


def approve(wf, change_id, actor):
    gov = ParameterGovernanceService(wf.store)
    with wf.mandate.reservation_lock(), gov._lock():
        change = gov._get_change(change_id)
        state = registry(wf.store)
        sid = change.strategy_id.removeprefix("registry/")
        if sid not in state.entries or change.strategy_id != "registry/" + sid:
            raise ValueError("unknown registry change")
        old = state.entries[sid]
        new = StrategySpec.model_validate(change.proposed_parameters)
        if new.strategy_id != sid or new.version != old.version + 1:
            raise ValueError("stale registry change")
        account = wf.store.get_account_state()
        check_total({**state.entries, sid: new}, account.equity if account else 0)
        if (
            sid == COMBINED
            and new.mode != "off"
            and any(state.entries[k].mode == "off" for k in (RANKED, LLM))
        ):
            raise ValueError("combined strategy requires both source and reviewer")
        _promotion(wf, old, new)
        gov._approve(change_id, approved_by=actor, registry=True)
        return _apply(wf, state, new, actor, change_id)


def describe(wf):
    from .sleeves import book
    from .scoring import StrategyScorer

    state = registry(wf.store, wf.broker.broker_name)
    ledger = book(wf.store)
    gov = ParameterGovernanceService(wf.store)
    records = wf.store.list_backtests(limit=10000)
    reports = wf.store.list_daily_reports(limit=1)
    daily = (
        reports[0].performance_summary.get("by_market", {}).get("us_equity", {})
        if reports
        else {}
    )
    result = []
    for sid in (LLM, LONG, RANKED, COMBINED):
        e = state.entries[sid]
        snapshot = gov.active_snapshot(sid)
        e.parameters = snapshot.id if snapshot else None
        recent = next((r for r in records if r.strategy_id == sid), None)
        result.append(
            {
                **e.model_dump(),
                "daily": daily.get(sid),
                "market_spec": markets(wf.broker.broker_name)[0],
                "auto_approve": wf.store.paper_permission().auto_approve
                if sid == LLM and e.mode == "paper"
                else False,
                "sleeve": [p for p in ledger.rows() if p.strategy_id == sid],
                "sleeve_version": ledger.version,
                "manual": [p for p in ledger.rows() if p.strategy_id == "manual"],
                "changes": [
                    v for v in state.changes if v["after"]["strategy_id"] == sid
                ],
                "pending": [
                    c
                    for c in wf.store.list_parameter_changes(
                        strategy_id="registry/" + sid
                    )
                    if c.status == "proposed"
                ],
                "score": StrategyScorer().score([recent])[0] if recent else None,
                "overrides": overrides(state),
            }
        )
    return result
