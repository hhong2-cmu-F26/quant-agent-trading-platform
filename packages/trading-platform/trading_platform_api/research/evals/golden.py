"""Golden evaluation cases mined from decisions whose outcome is known.

A case is a past research run whose result is in: settled against its benchmark
(decision memory) or closed at the broker with a realized gain (Phase I). The
miner selects cases rather than sampling them:

* ``clear_win``: a Buy/Overweight or Sell/Underweight call that was right by at
  least the threshold.
* ``clear_loss``: such a call that was wrong by at least the threshold.
* ``disagreement``: a Hold that missed a move of at least the threshold.
* ``costly_loss``: a decision that cost an agent's credit key at least the pin
  threshold (``credit_pin_points``, docs/agent-credit.md). It is taken first, and
  whatever the move's size.

Within each kind the largest moves come first. Moves under the threshold are
skipped as noise. Each case keeps a copy of the stored bars, news and
fundamentals the agents could see on its date, so a replay reads the same inputs
every time. A case is a candidate until an operator approves it; only approved
cases are replayed.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from dataclasses import dataclass
from typing import Any

from ...broker.results import latest_realized
from ...data.documents import end_of_day
from ...core.models import (
    GoldenCase,
    CaseReview,
    OrderSide,
    ProposalStatus,
    ResearchRun,
    ResearchRunStatus,
    is_eval_run,
)
from ...core.store import PublishedWindow, Repository
from ..bridge.plan import STRATEGY_ID
from ..credit.ledger import CreditConfig
from ..credit.prompts import costly_runs
from ..parameters import active_research_parameters
from .evaluation import DIRECTION
from ..tools.market_tools import WARMUP_DAYS

DEFAULT_THRESHOLD = 0.02
DEFAULT_PER_SELECTION = 10
SELECTIONS = ("costly_loss", "clear_win", "clear_loss", "disagreement")
NEWS_LOOKBACK_DAYS = 90
MAX_NEWS = 200


def outcome_return(outcome: dict[str, Any]) -> float | None:
    """The return a case is judged by: alpha when settled, else the realized return."""
    for key in ("alpha_return", "realized_return"):
        value = outcome.get(key)
        if value is not None:
            return float(value)
    return None


def outcome_sign(outcome: dict[str, Any]) -> int:
    value = outcome_return(outcome)
    if value is None and outcome.get("realized_gain") is not None:
        value = float(outcome["realized_gain"])
    if not value:
        return 0
    return 1 if value > 0 else -1


def classify(
    rating: str | None, outcome: dict[str, Any], threshold: float
) -> tuple[str, float] | None:
    """(selection, score) for a decision and its outcome, or None when it's noise.

    A broker trade with no computable return is judged by the sign of its gain and
    always passes the threshold: it is what actually happened.
    """
    value = outcome_return(outcome)
    sign = outcome_sign(outcome)
    if sign == 0:
        return None
    magnitude = abs(value) if value is not None else threshold
    if magnitude < threshold:
        return None
    direction = DIRECTION.get(rating or "", 0)
    if direction == 0:
        return ("disagreement", magnitude) if rating == "Hold" else None
    return ("clear_win" if direction == sign else "clear_loss", magnitude)


def _realized_by_run(store: Repository) -> dict[str, dict[str, Any]]:
    """Realized gains of research-strategy trades, keyed by the research run that opened them."""
    latest = latest_realized(store)
    if not latest or not latest.get("supported"):
        return {}
    trades = [
        t for t in latest.get("trades") or [] if t.get("strategy_id") == STRATEGY_ID
    ]
    if not trades:
        return {}
    runs_by_proposal = {
        r.proposal_id: r
        for r in store.list_research_runs(limit=10_000)
        if r.proposal_id
    }
    entries = [
        p
        for p in store.list_proposals(limit=10_000)
        if p.strategy_id == STRATEGY_ID
        and p.side == OrderSide.BUY
        and p.status == ProposalStatus.FILLED
        and p.id in runs_by_proposal
    ]
    found: dict[str, dict[str, Any]] = {}
    for trade in trades:
        symbol = str(trade.get("symbol") or "").upper()
        day = trade.get("date")
        if not day:
            continue
        cutoff = end_of_day(day)
        opened = [
            p
            for p in entries
            if p.symbol == symbol and p.created_at.astimezone(UTC) <= cutoff
        ]
        if not opened:
            continue
        entry = max(opened, key=lambda p: p.created_at)
        run = runs_by_proposal[entry.id]
        gain = float(trade["realized_gain"])
        notional = _entry_notional(store, entry)
        record = found.setdefault(
            run.id, {"realized_gain": 0.0, "realized_trades": 0, "notional": notional}
        )
        record["realized_gain"] = round(record["realized_gain"] + gain, 2)
        record["realized_trades"] += 1
        record["closed_on"] = max(day, record.get("closed_on", day))
    for record in found.values():
        notional = record.pop("notional")
        record["realized_return"] = (
            record["realized_gain"] / notional if notional else None
        )
    return found


def _entry_notional(store: Repository, proposal) -> float | None:
    for order in store.list_broker_orders(limit=10_000):
        if (
            order.proposal_id == proposal.id
            and order.filled_quantity
            and order.average_fill_price
        ):
            return float(order.filled_quantity) * float(order.average_fill_price)
    if proposal.limit_price:
        return float(proposal.quantity) * float(proposal.limit_price)
    return None


def freeze_inputs(store: Repository, symbol: str, trade_date: str) -> dict[str, Any]:
    """Copies of the stored bars, news and fundamentals visible on ``trade_date``."""
    cutoff = end_of_day(trade_date)
    first_day = (
        datetime.strptime(trade_date, "%Y-%m-%d") - timedelta(days=WARMUP_DAYS)
    ).date()
    bars = [
        b
        for b in store.list_price_bars(symbol, limit=5_000, as_of=cutoff)
        if b.timestamp.date() >= first_day
    ]
    since = cutoff - timedelta(days=NEWS_LOOKBACK_DAYS)
    news = store.list_research_documents(
        symbol,
        "news",
        published=PublishedWindow(since=since, as_of=cutoff),
        limit=MAX_NEWS,
    )
    fundamentals = store.list_research_documents(
        symbol, "fundamentals", published=PublishedWindow(as_of=cutoff), limit=50
    )
    if fundamentals:
        day = fundamentals[0].fetched_at.date()
        fundamentals = [d for d in fundamentals if d.fetched_at.date() == day]
    return {
        "bars": [b.model_dump(mode="json") for b in bars],
        "documents": [d.model_dump(mode="json") for d in [*news, *fundamentals]],
    }


def summarize_inputs(inputs: dict[str, Any]) -> dict[str, Any]:
    bars = inputs.get("bars") or []
    documents = inputs.get("documents") or []
    fundamentals = [d for d in documents if d.get("kind") == "fundamentals"]
    return {
        "bar_count": len(bars),
        "first_bar": bars[0]["timestamp"][:10] if bars else None,
        "last_bar": bars[-1]["timestamp"][:10] if bars else None,
        "news_count": sum(1 for d in documents if d.get("kind") == "news"),
        "fundamentals_as_of": fundamentals[0]["fetched_at"][:10]
        if fundamentals
        else None,
    }


def _candidates(store: Repository) -> dict[str, dict[str, Any]]:
    """Known outcomes keyed by research run id, merged from settlement and the broker."""
    found: dict[str, dict[str, Any]] = {}
    for outcome in store.list_decision_outcomes(limit=10_000):
        found[outcome.research_run_id] = {
            "sources": ["research_decision"],
            "outcome": {
                "alpha_return": outcome.alpha_return,
                "raw_return": outcome.raw_return,
                "benchmark_return": outcome.benchmark_return,
                "benchmark": outcome.benchmark,
                "holding_days": outcome.holding_days,
                "resolution_date": outcome.resolution_date,
            },
        }
    for run_id, realized in _realized_by_run(store).items():
        entry = found.setdefault(run_id, {"sources": [], "outcome": {}})
        entry["sources"].append("broker_trade")
        entry["outcome"].update(realized)
    return found


@dataclass(frozen=True)
class MiningPlan:
    """What a mining pass adds: a move must clear ``threshold`` to count, at most
    ``per_selection`` cases of each kind in ``selections``, and with ``audit_empty``
    off it audits only when it adds one."""

    threshold: float = DEFAULT_THRESHOLD
    per_selection: int = DEFAULT_PER_SELECTION
    selections: tuple[str, ...] = SELECTIONS
    audit_empty: bool = True
    run_ids: frozenset[str] | None = None

    def __post_init__(self) -> None:
        if self.threshold <= 0:
            raise ValueError("threshold must be positive")
        if self.per_selection < 1:
            raise ValueError("per_selection must be at least 1")
        unknown = set(self.selections) - set(SELECTIONS)
        if unknown:
            raise ValueError(f"unknown selections: {sorted(unknown)}")


_Ranked = tuple[float, ResearchRun, dict[str, Any]]


def mine_golden_cases(
    store: Repository, plan: MiningPlan = MiningPlan()
) -> dict[str, Any]:
    """Add candidate cases for decisions not yet considered. Returns what was added and skipped.

    The settle task adds only costly losses on its own (``plan.selections``).
    """
    ranked, skipped = _rank(store, plan.threshold)
    added: list[GoldenCase] = []
    no_bars = 0
    for selection in plan.selections:
        taken = 0
        for item in sorted(
            ranked[selection], key=lambda x: (-x[0], x[1].trade_date, x[1].symbol)
        ):
            if taken >= plan.per_selection:
                break
            _, run, _ = item
            if plan.run_ids is not None and run.id not in plan.run_ids:
                continue
            inputs = freeze_inputs(store, run.symbol, run.trade_date)
            if not inputs["bars"]:
                no_bars += 1
                continue
            added.append(store.save_golden_case(_case(item, selection, inputs)))
            taken += 1
    skipped["no_stored_bars"] = no_bars
    result = {
        "added": len(added),
        "case_ids": [c.id for c in added],
        "by_selection": {
            s: sum(1 for c in added if c.selection == s) for s in SELECTIONS
        },
        "skipped": skipped,
        "threshold": plan.threshold,
    }
    if added or plan.audit_empty:
        store.audit("golden_cases_mined", **result)
    return result


def _rank(
    store: Repository, threshold: float
) -> tuple[dict[str, list[_Ranked]], dict[str, int]]:
    """Each selection's new candidates with their scores, and counts of those skipped."""
    params, _ = active_research_parameters(store)
    costly = costly_runs(store, CreditConfig.from_params(params))
    known = {c.research_run_id for c in store.list_golden_cases(limit=100_000)}
    ranked: dict[str, list[_Ranked]] = {s: [] for s in SELECTIONS}
    skipped = {"already_considered": 0, "noise": 0, "not_research": 0}
    for run_id, entry in _candidates(store).items():
        if run_id in known:
            skipped["already_considered"] += 1
            continue
        run = store.get_research_run(run_id)
        if run is None or run.status != ResearchRunStatus.COMPLETED or is_eval_run(run):
            skipped["not_research"] += 1
            continue
        picked = (
            ("costly_loss", float(-costly[run_id]))
            if run_id in costly
            else classify(run.rating, entry["outcome"], threshold)
        )
        if picked is None:
            skipped["noise"] += 1
            continue
        selection, score = picked
        ranked[selection].append((score, run, entry))
    return ranked, skipped


def _case(item: _Ranked, selection: str, inputs: dict[str, Any]) -> GoldenCase:
    score, run, entry = item
    return GoldenCase(
        research_run_id=run.id,
        symbol=run.symbol,
        trade_date=run.trade_date,
        sources=entry["sources"],
        original_rating=run.rating,
        selection=selection,
        selection_score=round(score, 6),
        outcome=entry["outcome"],
        instrument_context=run.instrument_context,
        inputs=inputs,
        input_summary=summarize_inputs(inputs),
    )


def review_case(store: Repository, case_id: str, review: CaseReview) -> GoldenCase:
    """Approve a case into the evaluation set, or reject it (also retires an approved case)."""
    case = store.get_golden_case(case_id)
    if case is None:
        raise ValueError("golden case not found")
    case = case.model_copy(update=review.changes())
    store.save_golden_case(case)
    store.audit(
        "golden_case_reviewed",
        case_id=case.id,
        status=review.status.value,
        reviewed_by=review.reviewed_by,
        note=review.note,
    )
    return case


def case_for_display(case: GoldenCase) -> dict[str, Any]:
    """A case without its frozen inputs, which can be large."""
    return case.model_dump(mode="json", exclude={"inputs"})
