"""Analyst leans (Phase M.2, docs/agent-credit.md).

Each analyst opens its report with a one-line lean: its own direction on the stock
and how sure it is. The lean is read back in code, stored on the run, and scored
like a rating once the decision settles, so each analyst earns its own credit.

The sentiment analyst already writes a structured header (band and confidence), so
its lean is read from that header.
"""

from __future__ import annotations

import re
import unicodedata

LEAN_INSTRUCTION = (
    "\n\nOnce you have the data you need, open your final report with exactly one line "
    "in this form, before anything else:\n"
    "**Lean:** Bullish | Neutral | Bearish (Confidence: Low | Medium | High)\n"
    "choosing one direction and one confidence, for example `**Lean:** Bearish (Confidence: Medium)`. "
    "Write it in the final report itself, even if you said it earlier. "
    "It is your own view of how the stock will do against the market over the time a "
    "trade on this decision would be held, from your evidence only. Say Neutral when "
    "your evidence doesn't point either way; don't lean to agree with anyone else."
)

_LEAN = re.compile(
    r"^\W*lean\W*\s*(bullish|neutral|bearish)\b.*?confidence\W*\s*(low|medium|high)\b",
    re.IGNORECASE,
)
_DIRECTIONS = re.compile(r"\b(bullish|neutral|bearish)\b", re.IGNORECASE)
_MORE_CONFIDENCE = re.compile(
    r"\s*(?:\||/|,|or\b)\s*(low|medium|high)\b", re.IGNORECASE
)
# The rendered header ("**Overall Sentiment:** **Bullish**"), or the bare field a
# provider without structured output may write instead ("overall_band: Bullish").
_SENTIMENT_BAND = re.compile(
    r"(?:overall sentiment|overall[_ ]band)\W*\s*"
    r"(mildly bullish|mildly bearish|bullish|bearish|neutral|mixed)\b",
    re.IGNORECASE,
)
_SENTIMENT_CONFIDENCE = re.compile(
    r"^\W*confidence\W*\s*(low|medium|high)\b", re.IGNORECASE
)
# How many non-empty lines a lean may sit in. The free-text sentiment fields may
# come after a short preamble.
_HEAD_LINES = 4
_SENTIMENT_HEAD_LINES = 8

BANDS = {
    "bullish": "Bullish",
    "mildly bullish": "Bullish",
    "neutral": "Neutral",
    "mixed": "Neutral",
    "mildly bearish": "Bearish",
    "bearish": "Bearish",
}


def lean_rating(direction: str, confidence: str, strong: bool = True) -> str:
    """A lean as a rating: a high-confidence call counts in full, the rest at half."""
    full = strong and confidence == "high"
    if direction == "Bullish":
        return "Buy" if full else "Overweight"
    if direction == "Bearish":
        return "Sell" if full else "Underweight"
    return "Hold"


def parse_lean(report_key: str, text: str) -> dict[str, str] | None:
    """The lean an analyst's report opens with, or None when it has none.

    Only the first few non-empty lines are read: a lean quoted later in the report
    may be someone else's.
    """
    if not isinstance(text, str) or not text:
        return None
    limit = _SENTIMENT_HEAD_LINES if report_key == "sentiment_report" else _HEAD_LINES
    lines = [
        line.strip()
        for line in unicodedata.normalize("NFKC", text).splitlines()
        if line.strip()
    ][:limit]
    if report_key == "sentiment_report":
        band = next((m for line in lines if (m := _SENTIMENT_BAND.search(line))), None)
        conf = next(
            (m for line in lines if (m := _SENTIMENT_CONFIDENCE.match(line))), None
        )
        if band is None or conf is None:
            return None
        raw_band = band.group(1).lower()
        direction = BANDS[raw_band]
        confidence = conf.group(1).lower()
        return {
            "direction": direction,
            "confidence": confidence,
            "rating": lean_rating(
                direction, confidence, strong=not raw_band.startswith("mildly")
            ),
        }
    for line in lines:
        match = _LEAN.match(line)
        # A line naming more than one direction or confidence is the template
        # copied back, not a call.
        if match and not _ambiguous(line, match):
            direction = match.group(1).capitalize()
            confidence = match.group(2).lower()
            return {
                "direction": direction,
                "confidence": confidence,
                "rating": lean_rating(direction, confidence),
            }
    return None


def _ambiguous(line: str, match: re.Match[str]) -> bool:
    """Whether the lean names more than one direction, or more than one confidence.

    That is the template copied back ("Bullish | Neutral | Bearish"), not a call.
    Words after the confidence, such as "despite bullish news", don't count.
    """
    directions = {m.lower() for m in _DIRECTIONS.findall(line[: match.start(2)])}
    more = _MORE_CONFIDENCE.match(line[match.end() :])
    return len(directions) > 1 or more is not None


def run_leans(reports: dict[str, str]) -> dict[str, dict[str, str]]:
    """Every analyst's lean found in a run's reports, keyed by report.

    Never raises: a report that can't be read just has no lean, so it can't fail
    the run it belongs to.
    """
    leans = {}
    for key, text in (reports or {}).items():
        try:
            lean = parse_lean(key, text)
        except Exception:
            lean = None
        if lean is not None:
            leans[key] = lean
    return leans


def missing_leans(
    reports: dict[str, str], leans: dict[str, dict[str, str]]
) -> list[str]:
    """The analyst reports that were written but carry no lean."""
    return sorted(
        key for key, text in (reports or {}).items() if text and key not in leans
    )
