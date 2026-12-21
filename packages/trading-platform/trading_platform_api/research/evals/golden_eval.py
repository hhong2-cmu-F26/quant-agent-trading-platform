"""Replay the approved golden cases with one set of research parameters.

Each case runs through the normal research graph, but its tools read only the
case's frozen bars, news and fundamentals: no vendor is called, no data is
fetched, no portfolio or memory context is added. The same set therefore gives
the same inputs every time, and two parameter sets can be compared case by case.

The replay records the hit rate against the known outcome, the mean outcome
return per rating (alpha for settled decisions, the realized return for closed
trades), the evidence gate's pass rate and tokens. A research parameter change
needs such a result before it can be approved (``require_eval``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ...data.errors import VendorNotConfiguredError
from ...core.market_data import PriceBar
from ...core.models import (
    EVAL_AGENT_PREFIX,
    EvalRun,
    EvalRunStatus,
    GoldenCase,
    GoldenCaseStatus,
    ParameterChangeStatus,
    ResearchDocument,
    ResearchRunStatus,
    StrategyParameterChange,
    utc_now,
)
from ...core.store import InMemoryStore, Repository
from ..bridge.plan import STRATEGY_ID
from ..llm.budget import BudgetExceeded
from .evaluation import DIRECTION
from .golden import outcome_return, outcome_sign
from ..tools.market_tools import MarketDataToolkit
from ..credit.ledger import CreditConfig
from ..credit.prompts import records_shown
from ..credit.tiers import MIN_HISTORY_DAYS, SIZE_MODE, history_days
from ..planner import is_dynamic
from ..parameters import active_research_parameters, validate_research_parameters
from ..tools.research_tools import (
    DataSources,
    SentimentFeeds,
    build_fundamentals_tools,
    build_news_tools,
)

if TYPE_CHECKING:
    from ..service import ResearchService

MAX_CASES = 200
REPLAY_NOTE = "replays read only the case's stored data"


class _StoredOnlyVendor:
    """Stands in for every live vendor during a replay: each call is 'not configured'."""

    def __getattr__(self, name: str):
        if name.startswith("__"):
            raise AttributeError(name)

        def unavailable(*args, **kwargs):
            raise VendorNotConfiguredError(f"{name}: {REPLAY_NOTE}")

        return unavailable


def case_store(case: GoldenCase) -> InMemoryStore:
    store = InMemoryStore()
    store.save_price_bars(
        [PriceBar.model_validate(b) for b in case.inputs.get("bars") or []]
    )
    store.save_research_documents(
        [ResearchDocument.model_validate(d) for d in case.inputs.get("documents") or []]
    )
    return store


def replay_tools(case: GoldenCase, data: InMemoryStore | None = None) -> dict[str, Any]:
    """Analyst tools that serve only the case's frozen data."""
    data = data or case_store(case)
    vendor = _StoredOnlyVendor()
    sources = DataSources(yahoo=vendor)
    return {
        "market": MarketDataToolkit(data, ingestion=None).as_tools(),
        "news": build_news_tools(vendor, sources, data),
        "fundamentals": build_fundamentals_tools(vendor, sources, data),
        "social": SentimentFeeds(sources, data),
    }


def _resolve_parameters(
    store: Repository, parameters: dict[str, Any] | None, change_id: str | None
) -> tuple[dict[str, Any], str | None, StrategyParameterChange | None]:
    if change_id:
        change = store.get_parameter_change(change_id)
        if change is None:
            raise ValueError("parameter change not found")
        if change.strategy_id != STRATEGY_ID:
            raise ValueError(
                f"only {STRATEGY_ID} changes are evaluated on the golden set"
            )
        if change.status != ParameterChangeStatus.PROPOSED:
            raise ValueError("parameter change is not proposed")
        return dict(change.proposed_parameters), None, change
    if parameters is not None:
        return validate_research_parameters(parameters), None, None
    params, snapshot_id = active_research_parameters(store)
    return params, snapshot_id, None


def run_golden_eval(
    service: "ResearchService",
    *,
    parameters: dict[str, Any] | None = None,
    change_id: str | None = None,
    label: str = "",
) -> EvalRun:
    """Replay every approved case with the active parameters, ``parameters``, or a proposed change's."""
    store = service.store
    # Its own instance: switching models for the tested parameters mustn't reach
    # live runs on the shared service.
    replayer = service.replica()
    if parameters is not None and change_id:
        raise ValueError("give parameters or change_id, not both")
    params, snapshot_id, change = _resolve_parameters(store, parameters, change_id)
    cases = _approved_cases(store)
    if not label:
        label = (
            f"change {change.id}"
            if change
            else "proposed parameters"
            if parameters is not None
            else f"active {snapshot_id}"
            if snapshot_id
            else "defaults"
        )
    record = store.save_eval_run(
        EvalRun(
            label=label,
            parameters=params,
            parameter_snapshot_id=snapshot_id,
            change_id=change.id if change else None,
            case_ids=[c.id for c in cases],
        )
    )
    store.audit(
        "research_eval_started",
        eval_id=record.id,
        cases=len(cases),
        change_id=record.change_id,
        parameter_snapshot_id=snapshot_id,
    )
    replay = _Replay(replayer, record.id, params, snapshot_id)
    rows: list[dict[str, Any]] = []
    stopped: str | None = None
    for case in cases:
        if stopped:
            rows.append(_row(case, error=f"not run: {stopped}"))
            continue
        row, stopped = replay.case(case)
        rows.append(row)

    stopped = _score_replay(record, rows, replayer, stopped)
    record.status = EvalRunStatus.FAILED if stopped else EvalRunStatus.COMPLETED
    record.error = stopped
    record.completed_at = utc_now()
    store.save_eval_run(record)
    if change is not None and record.status == EvalRunStatus.COMPLETED:
        _attach(store, change, record)
    store.audit(
        "research_eval_completed",
        eval_id=record.id,
        status=record.status.value,
        change_id=record.change_id,
        hit_rate=record.metrics["hit_rate"],
        gate_pass_rate=record.metrics["gate_pass_rate"],
        total_tokens=record.metrics["total_tokens"],
        failed=record.metrics["failed_count"],
    )
    return record


def _approved_cases(store: Repository) -> list[GoldenCase]:
    cases = store.list_golden_cases(
        status=GoldenCaseStatus.APPROVED.value, limit=MAX_CASES + 1
    )
    if not cases:
        raise ValueError("no approved golden cases; mine and approve some first")
    if len(cases) > MAX_CASES:
        raise ValueError(
            f"the golden set holds over {MAX_CASES} approved cases; reject some first"
        )
    return cases


@dataclass(frozen=True)
class _Replay:
    """Replays golden cases on one service with one eval's parameters."""

    replayer: "ResearchService"
    eval_id: str
    params: dict[str, Any]
    snapshot_id: str | None

    def case(self, case: GoldenCase) -> tuple[dict[str, Any], str | None]:
        """(the case's row, the budget error that stops the rest of the eval, or None)."""
        data = case_store(case)
        try:
            original = self.replayer.store.get_research_run(case.research_run_id)
            from ..service import RunOptions

            run = self.replayer.analyze(
                case.symbol,
                case.trade_date,
                RunOptions(
                    agent_id=f"{EVAL_AGENT_PREFIX}{self.eval_id}",
                    portfolio_context="",
                    past_context="",
                    parameters=self.params,
                    parameter_snapshot_id=self.snapshot_id,
                    instrument_context=case.instrument_context,
                    tools=replay_tools(case, data),
                    data_store=data,
                    credit_agent_id=(original.agent_id if original else None) or "-",
                ),
            )
        except BudgetExceeded as exc:
            return _row(case, error=f"BudgetExceeded: {exc}"), str(exc)
        except Exception as exc:  # noqa: BLE001 - one failed case shouldn't void the rest
            return _row(case, error=f"{type(exc).__name__}: {exc}"), None
        return _row(case, run=run), None


def _row(case: GoldenCase, run=None, error: str | None = None) -> dict[str, Any]:
    row: dict[str, Any] = {
        "case_id": case.id,
        "symbol": case.symbol,
        "trade_date": case.trade_date,
        "selection": case.selection,
        "original_rating": case.original_rating,
        "outcome_return": outcome_return(case.outcome),
        "outcome_sign": outcome_sign(case.outcome),
        "original_hit": _hit(case.original_rating, outcome_sign(case.outcome)),
        "rating": None,
        "hit": None,
        "gate_passed": None,
        "cited_share": None,
        "total_tokens": 0,
        "research_run_id": None,
        "error": error,
    }
    if run is not None:
        gate = run.evidence_gate or {}
        completed = run.status == ResearchRunStatus.COMPLETED
        row.update(
            {
                "rating": run.rating,
                "hit": _hit(run.rating, row["outcome_sign"]) if completed else None,
                "gate_passed": gate.get("passed"),
                "cited_share": gate.get("cited_share"),
                "total_tokens": int((run.usage or {}).get("total_tokens") or 0),
                "research_run_id": run.id,
                "error": None if completed else (run.error or "run did not complete"),
            }
        )
    return row


def _hit(rating: str | None, sign: int) -> bool | None:
    direction = DIRECTION.get(rating or "", 0)
    if not direction or not sign:
        return None
    return direction == sign


def _rate(values: list[bool]) -> float | None:
    return sum(values) / len(values) if values else None


def summarize_eval(rows: list[dict[str, Any]]) -> dict[str, Any]:
    done = [r for r in rows if r["error"] is None and r["rating"]]
    directional = [r for r in done if r["hit"] is not None]
    by_rating: dict[str, dict[str, Any]] = {}
    for rating in dict.fromkeys(r["rating"] for r in done):
        mine = [r for r in done if r["rating"] == rating]
        returns = [r["outcome_return"] for r in mine if r["outcome_return"] is not None]
        hits = [r["hit"] for r in mine if r["hit"] is not None]
        by_rating[rating] = {
            "count": len(mine),
            "hit_rate": _rate(hits),
            # alpha for settled cases, the realized return for closed trades
            "mean_outcome_return": sum(returns) / len(returns) if returns else None,
        }
    signed = [
        DIRECTION[r["rating"]] * r["outcome_return"]
        for r in directional
        if r["outcome_return"] is not None
    ]
    gates = [bool(r["gate_passed"]) for r in done if r["gate_passed"] is not None]
    tokens = [r["total_tokens"] for r in done]
    original = [r["original_hit"] for r in rows if r["original_hit"] is not None]
    return {
        "case_count": len(rows),
        "completed_count": len(done),
        "failed_count": len(rows) - len(done),
        "directional_count": len(directional),
        "hit_rate": _rate([r["hit"] for r in directional]),
        "mean_directional_alpha": sum(signed) / len(signed) if signed else None,
        "by_rating": by_rating,
        "gate_pass_rate": _rate(gates),
        "total_tokens": sum(tokens),
        "mean_tokens": sum(tokens) / len(tokens) if tokens else None,
        "original_hit_rate": _rate(original),
        "notes": "Hit: the replayed rating's direction matched the case's known outcome. "
        "Holds have no direction. " + REPLAY_NOTE + ".",
    }


def _attach(
    store: Repository, change: StrategyParameterChange, record: EvalRun
) -> None:
    change = store.get_parameter_change(change.id) or change
    change.evidence = {
        **change.evidence,
        "eval_run_id": record.id,
        "eval_summary": eval_summary(record),
    }
    change.updated_at = utc_now()
    store.save_parameter_change(change)
    store.audit("parameter_change_evaluated", change_id=change.id, eval_id=record.id)


def eval_summary(record: EvalRun) -> dict[str, Any]:
    keys = (
        "case_count",
        "completed_count",
        "failed_count",
        "hit_rate",
        "mean_directional_alpha",
        "gate_pass_rate",
        "data_cases",
        "total_tokens",
    )
    return {
        "eval_id": record.id,
        "label": record.label,
        "status": record.status.value,
        **{k: record.metrics.get(k) for k in keys},
    }


def require_eval(store: Repository, change: StrategyParameterChange) -> EvalRun:
    """The completed golden-set eval of ``change``'s parameters, or ValueError."""
    eval_id = (change.evidence or {}).get("eval_run_id")
    record = store.get_eval_run(str(eval_id)) if eval_id else None
    if record is None:
        raise ValueError(
            "a research parameter change needs a golden-set eval before approval; "
            "run research.eval with this change_id"
        )
    _require_complete(record, change)
    proposed = change.proposed_parameters
    active, _ = active_research_parameters(store)
    if is_dynamic(proposed) and not is_dynamic(active):
        _require_no_worse(store, record, _FIXED)
    if records_shown(proposed) and not records_shown(active):
        _require_no_worse(store, record, _RECORDS)
    if (
        CreditConfig.from_params(proposed).mode == SIZE_MODE
        and CreditConfig.from_params(active).mode != SIZE_MODE
    ):
        days = history_days(store)
        if days < MIN_HISTORY_DAYS:
            raise ValueError(
                f"sizing by credit needs {MIN_HISTORY_DAYS} trading days of credit "
                f"history; there are {days}"
            )
        from ...ops.drill import judge_days

        if not judge_days(store)["passed"]:
            raise ValueError("credit sizing requires a passing Phase L paper drill")
    return record


def _require_complete(record: EvalRun, change: StrategyParameterChange) -> None:
    """The eval scored every case with the change's own parameters."""
    if record.status != EvalRunStatus.COMPLETED or not record.case_ids:
        raise ValueError(f"eval {record.id} did not complete on the golden set")
    failed = int(record.metrics.get("failed_count") or 0)
    if failed:
        raise ValueError(
            f"eval {record.id} has {failed} failed case(s); rerun it so every case is scored"
        )
    if not record.metrics.get("completed_count"):
        raise ValueError(f"eval {record.id} scored no cases")
    if not record.metrics.get("data_cases", {}).get("passed"):
        raise ValueError("golden eval must pass the market data cases")
    if record.parameters != change.proposed_parameters:
        raise ValueError(
            f"eval {record.id} ran with different parameters than this change"
        )


def _require_no_worse(store: Repository, record: EvalRun, how: _Comparison) -> None:
    """The eval holds up against an eval of the active parameters, as ``how`` judges it."""
    base = active_eval(store)
    if base is None:
        raise ValueError(how.missing_base)
    passed, reason = _against(base, record, how)
    if not passed:
        raise ValueError(f"{how.failure}: {reason}")


def comparison_evidence(
    store: Repository, change: StrategyParameterChange, record: EvalRun
) -> dict[str, Any]:
    """What an approval stores beside its eval: the base eval it was measured against.

    Set when the change turns on dynamic selection or credit records, which are
    judged against an eval of the active parameters; empty otherwise.
    """
    active, _ = active_research_parameters(store)
    compared = (is_dynamic(change.proposed_parameters) and not is_dynamic(active)) or (
        records_shown(change.proposed_parameters) and not records_shown(active)
    )
    base = active_eval(store) if compared else None
    if base is None:
        return {}
    comparison = compare_evals(base, record)
    return {
        "base_eval_id": base.id,
        "comparison": {k: v for k, v in comparison.items() if k != "rows"},
    }


@dataclass(frozen=True)
class _Comparison:
    """How a candidate eval is judged against a base eval of the active parameters:
    each eval's name, what the base is called, whether the candidate must beat its
    mean directional alpha (or only match it), and the messages approval raises."""

    names: tuple[str, str]
    base_label: str
    strictly: bool
    missing_base: str
    failure: str


_FIXED = _Comparison(
    ("fixed", "dynamic"),
    "the fixed graph",
    True,
    "turning on dynamic analyst selection needs an eval of the active "
    "(fixed) parameters to compare with; run research.eval without a change_id",
    "dynamic analyst selection didn't beat the fixed graph",
)
_RECORDS = _Comparison(
    ("without records", "with records"),
    "the run without records",
    False,
    "showing agents their credit records needs an eval of the active "
    "parameters (without records) to compare with; run research.eval "
    "without a change_id",
    "the eval with credit records is worse",
)


def beats_fixed(base: EvalRun, candidate: EvalRun) -> tuple[bool, str]:
    """Whether ``candidate`` (dynamic selection) beats ``base`` (the fixed graph) on the same cases.

    It must reach a higher mean directional alpha, with a hit rate, an evidence-gate
    pass rate and a number of directional calls no lower than the fixed graph's. Both
    evals must have scored every case, so the means cover the same cases.
    """
    return _against(base, candidate, _FIXED)


def no_worse_with_records(base: EvalRun, candidate: EvalRun) -> tuple[bool, str]:
    """Whether ``candidate`` (with credit records in the prompts) does at least as well as ``base``.

    The same measures as ``beats_fixed``, but an equal mean directional alpha passes:
    the records must not make the decisions worse (docs/agent-credit.md, M.3).
    """
    return _against(base, candidate, _RECORDS)


def _against(base: EvalRun, candidate: EvalRun, how: _Comparison) -> tuple[bool, str]:
    reason = (
        _not_comparable(base, candidate, how.names)
        or _fewer_calls(base.metrics, candidate.metrics, how)
        or _worse_alpha(base.metrics, candidate.metrics, how)
        or _lower_rates(base.metrics, candidate.metrics, how.base_label)
    )
    if reason:
        return False, reason
    return True, f"{'beats' if how.strictly else 'is no worse than'} {how.base_label}"


def _not_comparable(
    base: EvalRun, candidate: EvalRun, names: tuple[str, str]
) -> str | None:
    """Both evals must have scored every case of the same golden set."""
    if set(base.case_ids) != set(candidate.case_ids):
        return (
            f"evals {base.id} and {candidate.id} ran on different golden sets; "
            "rerun both on the current set"
        )
    for record, name in ((base, names[0]), (candidate, names[1])):
        failed = int(record.metrics.get("failed_count") or 0)
        if failed:
            return (
                f"the {name} eval {record.id} has {failed} failed case(s); "
                "rerun it so both evals score every case"
            )
    return None


def _fewer_calls(a: dict, b: dict, how: _Comparison) -> str | None:
    # Holding on the hard cases would raise the mean over fewer calls.
    if int(b.get("directional_count") or 0) < int(a.get("directional_count") or 0):
        return (
            f"the {how.names[1]} eval made {b.get('directional_count') or 0} directional "
            f"calls, fewer than {how.base_label}'s {a.get('directional_count') or 0}"
        )
    return None


def _worse_alpha(a: dict, b: dict, how: _Comparison) -> str | None:
    if b.get("mean_directional_alpha") is None:
        return f"the {how.names[1]} eval has no directional alpha to compare"
    if a.get("mean_directional_alpha") is None:
        return f"the {how.names[0]} eval has no directional alpha to compare"
    better = b["mean_directional_alpha"] > a["mean_directional_alpha"]
    if not better and (
        how.strictly or b["mean_directional_alpha"] < a["mean_directional_alpha"]
    ):
        return (
            f"mean directional alpha {b['mean_directional_alpha']:.4f} is "
            f"{'not above' if how.strictly else 'below'} {how.base_label}'s "
            f"{a['mean_directional_alpha']:.4f}"
        )
    return None


def _lower_rates(a: dict, b: dict, base_label: str) -> str | None:
    for key, name in (("hit_rate", "hit rate"), ("gate_pass_rate", "gate pass rate")):
        if a.get(key) is not None and (b.get(key) is None or b[key] < a[key]):
            return f"{name} {b.get(key)} is below {base_label}'s {a[key]}"
    return None


def active_eval(store: Repository) -> EvalRun | None:
    """The latest completed eval of the active snapshot, including the one its change was approved on
    (or of the defaults when none is active)."""
    params, snapshot_id = active_research_parameters(store)
    snapshot = store.get_parameter_snapshot(snapshot_id) if snapshot_id else None
    approved_change = snapshot.approved_change_id if snapshot else None
    for record in store.list_eval_runs(limit=500):
        if record.suite != "research":
            continue
        if record.status != EvalRunStatus.COMPLETED or record.parameters != params:
            continue
        if record.change_id is None and record.parameter_snapshot_id == snapshot_id:
            return record
        # The eval that justified the active snapshot's approval ran on its parameters.
        if record.change_id is not None and record.change_id == approved_change:
            return record
    return None


def approval_view(store: Repository, change: StrategyParameterChange) -> dict[str, Any]:
    """A change's eval next to the active snapshot's, for the approval screen."""
    eval_id = (change.evidence or {}).get("eval_run_id")
    mine = store.get_eval_run(str(eval_id)) if eval_id else None
    current = active_eval(store)
    try:
        require_eval(store, change)
        ready, reason = True, None
    except ValueError as exc:
        ready, reason = False, str(exc)
    return {
        "change_id": change.id,
        "ready_to_approve": ready,
        "reason": reason,
        "change_eval": eval_summary(mine) if mine else None,
        "active_eval": eval_summary(current) if current else None,
        "comparison": compare_evals(current, mine) if mine and current else None,
    }


def compare_evals(base: EvalRun, candidate: EvalRun) -> dict[str, Any]:
    """Two evals side by side, case by case (cases in only one eval show a blank side)."""
    left = {r["case_id"]: r for r in base.cases}
    right = {r["case_id"]: r for r in candidate.cases}
    rows = []
    for case_id in dict.fromkeys([*left, *right]):
        a, b = left.get(case_id), right.get(case_id)
        ref = a or b
        rows.append(
            {
                "case_id": case_id,
                "symbol": ref["symbol"],
                "trade_date": ref["trade_date"],
                "selection": ref["selection"],
                "outcome_return": ref["outcome_return"],
                "base": _side(a),
                "candidate": _side(b),
                "changed": (a or {}).get("rating") != (b or {}).get("rating"),
            }
        )
    keys = (
        "hit_rate",
        "mean_directional_alpha",
        "gate_pass_rate",
        "total_tokens",
        "failed_count",
    )
    return {
        "base": eval_summary(base),
        "candidate": eval_summary(candidate),
        "delta": {
            k: _delta(base.metrics.get(k), candidate.metrics.get(k)) for k in keys
        },
        "changed_count": sum(r["changed"] for r in rows),
        "shared_case_count": len(set(left) & set(right)),
        "rows": rows,
    }


def _side(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        k: row.get(k)
        for k in (
            "rating",
            "hit",
            "gate_passed",
            "total_tokens",
            "error",
            "research_run_id",
        )
    }


def _delta(a, b):
    return None if a is None or b is None else b - a


def _score_replay(record, rows, replayer, stopped):
    record.cases = rows
    record.metrics = summarize_eval(rows)
    if not stopped and record.metrics["completed_count"]:
        from .data_cases import evaluate

        try:
            result = evaluate(replayer)
            record.metrics["data_cases"] = result
            if not result["passed"]:
                record.metrics["data_case_failures"] = [
                    k for k, row in result["cases"].items() if not row["passed"]
                ]
            record.metrics["total_tokens"] += result["tokens"]
        except Exception as exc:  # noqa: BLE001 - preserve replay evidence and fail closed
            stopped = f"data eval failed: {type(exc).__name__}"
            record.metrics["data_cases"] = {"passed": False, "error": stopped}
    return stopped
