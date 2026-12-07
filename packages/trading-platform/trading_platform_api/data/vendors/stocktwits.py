"""StockTwits public symbol-stream fetcher.

StockTwits exposes a per-symbol message stream at
``api.stocktwits.com/api/2/streams/symbol/{ticker}.json`` that requires no
API key, no OAuth, and no registration. Each message includes a
user-labeled sentiment field (``Bullish``/``Bearish``/null), the message
body, timestamp, and posting user.

The function is deliberately self-contained: short timeout, graceful
degradation on any HTTP or parse failure, and a string return type so
the calling agent gets a uniform interface regardless of whether the
network call succeeded.
"""

from __future__ import annotations

import contextlib
import html
import http.client
import json
import logging
from datetime import datetime
from urllib.request import Request, urlopen

from ..date_window import DateRange, coverage_gap, in_window
from ..symbols import crypto_base

logger = logging.getLogger(__name__)

_API = "https://api.stocktwits.com/api/2/streams/symbol/{ticker}.json"
_UA = "tradingagents/0.2 (+https://github.com/TauricResearch/TradingAgents)"


def _created_at(message) -> datetime | None:
    """Parse a message's ISO 8601 ``created_at``; None when missing or malformed."""
    raw = message.get("created_at")
    if not raw:
        return None
    with contextlib.suppress(ValueError, TypeError):
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    return None


def _within_window(messages, start_date, end_date):
    """Keep only messages published in [start_date, end_date] (look-ahead safe).

    No window (both None) leaves the list untouched for live callers. A message
    whose ``created_at`` (ISO 8601) is unparseable is dropped in a historical
    window, since we can't prove it isn't from after the as-of date (#1220).
    """
    if not (start_date and end_date):
        return messages
    start_dt = datetime.strptime(start_date, "%Y-%m-%d")
    end_dt = datetime.strptime(end_date, "%Y-%m-%d")
    return [m for m in messages if in_window(_created_at(m), start_dt, end_dt)]


def _body(message) -> str:
    """The message text; the API serves it HTML-escaped (``&amp;``, ``&#39;``)."""
    return html.unescape(message.get("body") or "")


def _stocktwits_symbol(ticker: str) -> str:
    """Map a crypto pair to StockTwits' ``<BASE>.X`` convention.

    StockTwits lists crypto as ``BTC.X`` (Yahoo's ``BTC-USD`` form 404s), so any
    crypto symbol resolves to its base plus ``.X``; other symbols pass through
    upper-cased.
    """
    base = crypto_base(ticker)
    return f"{base}.X" if base else ticker.strip().upper()


# Seconds to wait for the StockTwits stream.
TIMEOUT_SECONDS = 10.0


def fetch_stocktwits_messages(
    ticker: str,
    limit: int = 30,
    *,
    window: DateRange | None = None,
    screen=None,
) -> str:
    """Fetch recent StockTwits messages for ``ticker`` and return them as a
    formatted plaintext block ready for prompt injection.

    When ``window`` is given, messages are trimmed to it, so a historical run
    never sees today's chatter (#1220). The public stream only serves recent
    messages, so a window it cannot reach is reported as unavailable rather than
    as silence.

    ``screen``, when given, takes the message bodies and returns a keep flag per
    message and a note line that heads the block.

    Returns a placeholder string when the endpoint is unreachable, the
    symbol has no messages, or the response shape is unexpected — the
    caller never has to special-case None or exceptions.
    """
    data = _fetch_stream(ticker)
    if isinstance(data, str):
        return data
    fetched = data.get("messages", []) if isinstance(data, dict) else []
    start_date, end_date = (window.start, window.end) if window else (None, None)
    messages = _within_window(fetched, start_date, end_date)
    if not messages:
        return _no_messages(ticker, fetched, window)

    note = ""
    if screen:
        keep, note = screen([_body(m) for m in messages])
        screened = len(messages)
        messages = [m for m, kept in zip(messages, keep, strict=True) if kept]
        if not messages:
            return f"{note}\n\n<none of the {screened} StockTwits messages is about ${ticker.upper()}>"
    return _render(messages[:limit], note)


def _fetch_stream(ticker: str):
    """The stream's JSON, or a placeholder string when it can't be read."""
    url = _API.format(ticker=_stocktwits_symbol(ticker))
    req = Request(url, headers={"User-Agent": _UA, "Accept": "application/json"})
    try:
        with urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            return json.loads(resp.read())
    except (OSError, http.client.HTTPException, json.JSONDecodeError) as exc:
        # OSError covers URLError/TimeoutError/connection resets; HTTPException
        # covers chunked-transfer errors (IncompleteRead/BadStatusLine, #1024).
        logger.warning("StockTwits fetch failed for %s: %s", ticker, exc)
        return f"<stocktwits unavailable: {type(exc).__name__}>"


def _no_messages(ticker: str, fetched: list, window: DateRange | None) -> str:
    if window is None or not (window.start and window.end):
        return f"<no StockTwits messages found for ${ticker.upper()}>"
    gap = coverage_gap(
        (_created_at(m) for m in fetched),
        window,
        "StockTwits",
        f"messages about ${ticker.upper()}",
    )
    return gap or (
        f"<no StockTwits messages for ${ticker.upper()} within "
        f"{window.start}..{window.end}>"
    )


def _sentiment(message) -> str:
    """The author's Bullish/Bearish label, or "no-label"."""
    entities = message.get("entities") or {}
    sentiment_obj = entities.get("sentiment") or {}
    sentiment = sentiment_obj.get("basic") if isinstance(sentiment_obj, dict) else None
    return sentiment if sentiment in ("Bullish", "Bearish") else "no-label"


def _render(messages: list, note: str) -> str:
    """One line per message under a count of the sentiment labels."""
    lines, tags = [], []
    for m in messages:
        created = m.get("created_at", "")
        user = (m.get("user") or {}).get("username", "?")
        body = _body(m).replace("\n", " ").strip()
        if len(body) > 280:
            body = body[:280] + "…"
        tag = _sentiment(m)
        tags.append(tag)
        lines.append(f"[{created} · @{user} · {tag}] {body}")

    bullish, bearish = tags.count("Bullish"), tags.count("Bearish")
    unlabeled = tags.count("no-label")
    total = bullish + bearish + unlabeled
    bull_pct = round(100 * bullish / total) if total else 0
    bear_pct = round(100 * bearish / total) if total else 0
    summary = (
        f"Bullish: {bullish} ({bull_pct}%) · "
        f"Bearish: {bearish} ({bear_pct}%) · "
        f"Unlabeled: {unlabeled} · "
        f"Total: {total} most-recent messages"
    )
    return (f"{note}\n\n" if note else "") + summary + "\n\n" + "\n".join(lines)
