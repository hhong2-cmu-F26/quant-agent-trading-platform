"""Realized results from the broker, attributed to strategies.

Backtests estimate; the broker's realized profit and loss is what happened. This pulls
the window's realized total and the closed trades, and attributes each trade to the
strategy whose proposal produced the position: a sell proposal or a protective exit
on that symbol filled at or before the trade, else the latest filled buy before it.
A trade no proposal explains is "unattributed" (a manual trade, or another agent's).

Broker figures are reported next to the backtest score, not folded into it.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, date, datetime
from typing import Any

from .gateway import BrokerGateway
from ..core.models import (
    OrderProposal,
    OrderSide,
    ProposalStatus,
    ProtectiveOrderStatus,
)
from ..core.store import Repository

UNATTRIBUTED = "unattributed"
EVENT = "realized_results_recorded"


def _num(value: Any) -> float | None:
    if isinstance(value, dict):  # {"amount": "1.23", "currency": "USD"}
        value = value.get("amount")
    try:
        return None if value in (None, "") else float(value)
    except (TypeError, ValueError):
        return None


def _when(trade: dict[str, Any]) -> datetime | None:
    for key in (
        "executed_at",
        "closed_at",
        "date",
        "timestamp",
        "created_at",
        "trade_date",
    ):
        raw = trade.get(key)
        if raw:
            try:
                parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            except ValueError:
                continue
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


def realized_gain(trade: dict[str, Any]) -> float | None:
    for key in (
        "realized_gain",
        "realized_pnl",
        "realized_profit",
        "gain",
        "pnl",
        "profit",
    ):
        if key in trade:
            return _num(trade[key])
    return None


class RealizedResultsService:
    def __init__(self, store: Repository, broker: BrokerGateway):
        self.store = store
        self.broker = broker

    def _strategy(self, proposal: OrderProposal) -> str:
        return proposal.strategy_id or UNATTRIBUTED

    def attribute(self, trade: dict[str, Any], proposals: list[OrderProposal]) -> str:
        symbol = str(trade.get("symbol") or "").upper()
        when = _when(trade) or datetime.now(UTC)
        mine = [
            p
            for p in proposals
            if p.symbol == symbol and p.created_at.astimezone(UTC) <= when
        ]
        exits = [
            p
            for p in mine
            if p.side == OrderSide.SELL and p.status == ProposalStatus.FILLED
        ]
        exits += [
            p
            for p in mine
            if p.protective_order
            and p.protective_order.status
            in {
                ProtectiveOrderStatus.STOP_LOSS_FILLED,
                ProtectiveOrderStatus.TAKE_PROFIT_FILLED,
            }
        ]
        if exits:
            return self._strategy(max(exits, key=lambda p: p.updated_at))
        entries = [
            p
            for p in mine
            if p.side == OrderSide.BUY and p.status == ProposalStatus.FILLED
        ]
        return (
            self._strategy(max(entries, key=lambda p: p.created_at))
            if entries
            else UNATTRIBUTED
        )

    async def collect(
        self, start: date, end: date, span: str = "3month"
    ) -> dict[str, Any]:
        window = await self.broker.realized_pnl(start, end)
        trades = await self.broker.pnl_trades(span)
        if window is None and trades is None:
            return {"supported": False}
        proposals = self.store.list_proposals(limit=10_000)
        by_strategy: dict[str, dict[str, float]] = defaultdict(
            lambda: {"realized_gain": 0.0, "trade_count": 0, "wins": 0}
        )
        recorded_trades = []
        for trade in trades or []:
            gain = realized_gain(trade)
            if gain is None:
                continue
            strategy = self.attribute(trade, proposals)
            when = _when(trade)
            recorded_trades.append(
                {
                    "symbol": str(trade.get("symbol") or "").upper(),
                    "strategy_id": strategy,
                    "date": when.date().isoformat() if when else None,
                    "realized_gain": gain,
                }
            )
            bucket = by_strategy[strategy]
            bucket["realized_gain"] += gain
            bucket["trade_count"] += 1
            bucket["wins"] += gain > 0
        strategies = {
            strategy: {
                "realized_gain": round(b["realized_gain"], 2),
                "trade_count": int(b["trade_count"]),
                "win_rate": round(b["wins"] / b["trade_count"], 4)
                if b["trade_count"]
                else None,
            }
            for strategy, b in sorted(by_strategy.items())
        }
        result = {
            "supported": True,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "trade_span": span,
            "window": None
            if window is None
            else {k: window[k] for k in ("total", "rate_pct", "trade_count")},
            "by_strategy": strategies,
            "trades": recorded_trades,
        }
        self.store.audit(EVENT, **result)
        return result

    def latest(self) -> dict[str, Any] | None:
        return latest_realized(self.store)


def realized_on(store: Repository, day: date) -> dict[str, Any] | None:
    """Realized gain of the closed trades dated ``day`` in the last recorded results.

    None when no results are recorded, or the recorded trade window doesn't reach ``day``.
    """
    latest = latest_realized(store)
    if not latest or not latest.get("supported"):
        return None
    day_iso = day.isoformat()
    trades = [t for t in latest.get("trades") or [] if t.get("date") == day_iso]
    if not trades and not (latest.get("start", "") <= day_iso <= latest.get("end", "")):
        return None
    return {
        "realized_gain": round(sum(float(t["realized_gain"]) for t in trades), 2),
        "trade_count": len(trades),
        "wins": sum(1 for t in trades if float(t["realized_gain"]) > 0),
        "source": "broker",
        "recorded_end": latest.get("end"),
    }


def latest_realized(store: Repository) -> dict[str, Any] | None:
    """The last recorded broker results (``RealizedResultsService.collect``), if any."""
    events = [e for e in store.list_audit_events() if e.get("event_type") == EVENT]
    return events[-1].get("payload", events[-1]) if events else None
