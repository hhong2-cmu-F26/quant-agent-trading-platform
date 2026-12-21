"""How the reasoning checks behave on a live model (Phase L).

Every agent check was built and tested against a scripted model. Once a live
model runs, these figures show whether the checks hold up:

* **Evidence gate** on research runs: how many decisions passed and how many were
  held, the cited share (against the minimum) and the commonest reasons for a hold.
  A live model that cites less, or restates figures in forms the checker misses,
  shows up here as a low pass rate.
* **Desk and triage**: how often the answer's evidence check passed, and how
  often the model still wanted tools when the tool-round cap ended its search
  (``hit_cap``), so the answer may rest on less than it needed.
* Runs on the scripted provider are left out: they say nothing about a live model.
  Desk answers and diagnoses count only when they used tokens, which the scripted
  model doesn't report.

Eval replays and backtest runs are left out too: they aren't the platform's decisions.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
from typing import Any

from ..core.models import ResearchRunStatus, is_backtest_run, is_eval_run
from ..research.tools.evidence import GateConfig
from ..core.store import Repository

MAX_SCAN = 10_000
SCRIPTED = "scripted"


def _since(moment: Any, since: datetime | None) -> bool:
    if since is None:
        return True
    if moment is None:
        return False
    moment = moment if moment.tzinfo else moment.replace(tzinfo=UTC)
    return moment >= since


def _rate(hits: int, total: int) -> float | None:
    return round(hits / total, 4) if total else None


def _used_tokens(usage: dict[str, Any] | None) -> bool:
    return int((usage or {}).get("total_tokens") or 0) > 0


def research_gate(store: Repository, since: datetime | None = None) -> dict[str, Any]:
    runs = [
        r
        for r in store.list_research_runs(limit=MAX_SCAN)
        if not is_eval_run(r)
        and not is_backtest_run(r)
        and r.status == ResearchRunStatus.COMPLETED
        and (r.provider or "").lower() != SCRIPTED
        and _since(r.created_at, since)
    ]
    gated = [r for r in runs if r.evidence_gate]
    passed = [r for r in gated if r.evidence_gate.get("passed")]
    shares = [
        float(r.evidence_gate["cited_share"])
        for r in gated
        if isinstance(r.evidence_gate.get("cited_share"), int | float)
    ]
    minimum = GateConfig.from_env().min_cited_share
    reasons: Counter[str] = Counter()
    for run in gated:
        for reason in run.evidence_gate.get("reasons") or []:
            reasons[str(reason).split(" (")[0]] += 1
    return {
        "runs": len(runs),
        "recent_passed": sum(bool(r.evidence_gate.get("passed")) for r in gated[:10]),
        "gated": len(gated),
        "passed": len(passed),
        "pass_rate": _rate(len(passed), len(gated)),
        "min_cited_share": minimum,
        "mean_cited_share": round(sum(shares) / len(shares), 4) if shares else None,
        "below_min_cited_share": sum(1 for s in shares if s < minimum),
        "top_hold_reasons": reasons.most_common(5),
    }


def _readonly(records: list[Any], since: datetime | None, when: str) -> dict[str, Any]:
    kept = [
        r for r in records if _since(getattr(r, when), since) and _used_tokens(r.usage)
    ]
    gated = [r for r in kept if r.evidence_gate]
    passed = sum(1 for r in gated if r.evidence_gate.get("passed"))
    rounds = [r.usage.get("tool_rounds") for r in kept if r.usage.get("tool_rounds")]
    hit = sum(1 for r in rounds if r.get("hit_cap"))
    return {
        "answered": len(kept),
        "gate_pass_rate": _rate(passed, len(gated)),
        "with_round_counts": len(rounds),
        "hit_round_cap": hit,
        "hit_round_cap_rate": _rate(hit, len(rounds)),
    }


def report(store: Repository, since: datetime | None = None) -> dict[str, Any]:
    incidents = [
        i for i in store.list_incidents(limit=MAX_SCAN) if i.diagnosed_at is not None
    ]
    return {
        "since": since.isoformat() if since else None,
        "research": research_gate(store, since),
        "desk": _readonly(
            store.list_desk_questions(limit=MAX_SCAN), since, "created_at"
        ),
        "triage": _readonly(incidents, since, "diagnosed_at"),
    }
