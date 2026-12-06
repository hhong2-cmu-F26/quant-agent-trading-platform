# Adapted from TradingAgents tradingagents/reporting.py (Apache-2.0, upstream 8b22d43).
# Modified for quant-agent-trading-platform: renders a stored ResearchRun rather than
# a live graph state. See third_party/README.md.
"""A research run as markdown: one file per section plus ``complete_report.md``."""

from __future__ import annotations

from pathlib import Path

from ..models import ResearchRun

_ANALYSTS = (
    ("market_report", "market.md", "Market Analyst"),
    ("sentiment_report", "sentiment.md", "Sentiment Analyst"),
    ("news_report", "news.md", "News Analyst"),
    ("fundamentals_report", "fundamentals.md", "Fundamentals Analyst"),
)


def _header(run: ResearchRun) -> str:
    lines = [
        f"# Trading Analysis Report: {run.symbol}",
        "",
        f"- Analysis date: {run.trade_date}",
        f"- Research run: {run.id} ({run.status.value}"
        + (f", rating {run.rating}" if run.rating else "")
        + ")",
        f"- Models: {run.provider}, deep {run.deep_model}, quick {run.quick_model}",
        f"- Analysts: {', '.join(run.analysts)}",
    ]
    if run.completed_at:
        lines.append(
            f"- Completed: {run.completed_at:%Y-%m-%d %H:%M:%S} UTC"
            + (f" in {run.duration_seconds:.0f}s" if run.duration_seconds else "")
        )
    if run.usage.get("total_tokens"):
        lines.append(
            f"- Tokens: {run.usage['total_tokens']} over {run.usage.get('call_count', 0)} calls"
        )
    if run.proposal_id:
        lines.append(f"- Order proposal: {run.proposal_id}")
    return "\n".join(lines) + "\n\n"


def sections(run: ResearchRun) -> list[tuple[str, str, list[tuple[str, str, str]]]]:
    """(directory, heading, [(file, title, text)]) for each non-empty section."""
    out = []
    analysts = [
        (f, title, run.reports[key])
        for key, f, title in _ANALYSTS
        if run.reports.get(key)
    ]
    if analysts:
        out.append(("1_analysts", "I. Analyst Team Reports", analysts))
    research = [
        (f, t, x)
        for f, t, x in (
            ("debate.md", "Bull/Bear Debate", run.investment_debate),
            ("manager.md", "Research Manager", run.investment_plan),
        )
        if x
    ]
    if research:
        out.append(("2_research", "II. Research Team Decision", research))
    if run.trader_plan:
        out.append(
            (
                "3_trading",
                "III. Trading Team Plan",
                [("trader.md", "Trader", run.trader_plan)],
            )
        )
    if run.risk_debate:
        out.append(
            (
                "4_risk",
                "IV. Risk Management Team Decision",
                [("debate.md", "Risk Debate", run.risk_debate)],
            )
        )
    if run.final_decision:
        out.append(
            (
                "5_portfolio",
                "V. Portfolio Manager Decision",
                [("decision.md", "Portfolio Manager", run.final_decision)],
            )
        )
    if run.evidence_gate is not None or run.evidence:
        parts = []
        if run.evidence_gate is not None:
            parts.append(("check.md", "Evidence Check", _gate_text(run.evidence_gate)))
        if run.evidence:
            parts.append(
                (
                    "evidence.md",
                    "Evidence",
                    "\n\n".join(
                        f"#### [{item['id']}] {item['tool']}\n{item['text']}"
                        for item in run.evidence
                    ),
                )
            )
        out.append(("6_evidence", "VI. Evidence", parts))
    return out


def _gate_text(gate: dict) -> str:
    verdict = "passed" if gate.get("passed") else "held the decision (REVIEW)"
    if not gate.get("enforced", True):
        verdict += ", not enforced"
    lines = [
        f"The evidence gate {verdict}: {gate.get('cited_share', 0):.0%} of claims cite valid evidence "
        f"(minimum {gate.get('min_cited_share', 0):.0%}).",
        "",
    ]
    for claim in gate.get("claims") or []:
        mark = "ok" if claim.get("ok") else "NOT SUPPORTED"
        cited = ", ".join(claim.get("evidence") or []) or "no evidence"
        note = ""
        if claim.get("unmatched_numbers"):
            note += f"; not in evidence: {', '.join(claim['unmatched_numbers'])}"
        if claim.get("missing_evidence"):
            note += f"; unknown ids: {', '.join(claim['missing_evidence'])}"
        lines.append(f"- [{mark}] {claim.get('text', '')} ({cited}{note})")
    for reason in gate.get("reasons") or []:
        lines.append(f"- Reason: {reason}")
    return "\n".join(lines)


def render_report(run: ResearchRun) -> str:
    body = "\n\n".join(
        f"## {heading}\n\n"
        + "\n\n".join(f"### {title}\n{text}" for _, title, text in parts)
        for _, heading, parts in sections(run)
    )
    if run.error:
        body = f"## Run failed\n\n{run.error}\n\n" + body
    return _header(run) + body


def write_report_tree(run: ResearchRun, save_path: str | Path) -> Path:
    """Write the run's sections under ``save_path``; return the complete-report path."""
    save_path = Path(save_path)
    save_path.mkdir(parents=True, exist_ok=True)
    for directory, _, parts in sections(run):
        (save_path / directory).mkdir(exist_ok=True)
        for filename, _, text in parts:
            (save_path / directory / filename).write_text(text, encoding="utf-8")
    complete = save_path / "complete_report.md"
    complete.write_text(render_report(run), encoding="utf-8")
    return complete
