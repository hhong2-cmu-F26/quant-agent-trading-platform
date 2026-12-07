"""Check the broker's real replies against what the parser expects (Phase L).

The Robinhood adapter reads replies whose shapes were taken from the server's
guide text, since the agent account had no orders, approvals or closed trades to
look at. This module records the replies the live server actually sends and
checks each one for the fields the parser relies on.

* ``ReplyJournal`` is attached to the gateway when it is built with a store. For
  each tool in ``CHECKS`` it records a reply's shape (its keys, never its values)
  the first time the shape is seen, and every reply the check finds a problem
  with, as a ``broker_reply_recorded`` audit event. Polling the same shape again
  records nothing.
* ``report`` sums the recorded replies per tool: how many shapes were seen, the
  problems found, and which tools still have no real reply.

    python -m trading_platform_api.broker.mcp.reply_check [--since YYYY-MM-DD]

Exit code 0 when every checked tool has a recorded reply without problems, 1
otherwise. Run it after the week of small live orders.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from ..gateway import advanced_order_legs
from ..results import _when, realized_gain
from ...core.store import Repository

EVENT = "broker_reply_recorded"
# A recorded shape is cut to this many characters of JSON.
MAX_REPLY_CHARS = 20_000
# Items of a list reply that are checked.
MAX_ITEMS = 20


def _order_of(data: dict[str, Any], key: str) -> dict[str, Any]:
    value = data.get(key)
    return value if isinstance(value, dict) else data


def check_place_equity_order(data: dict[str, Any]) -> list[str]:
    order = _order_of(data, "order")
    problems = []
    if not (order.get("id") or order.get("order_id")):
        problems.append(
            "no order id (order.id or order_id); the order is tracked by its ref id"
        )
    if not (
        order.get("state")
        or order.get("status")
        or "customer_approval_required" in data
    ):
        problems.append(
            "no state, status or customer_approval_required; the status defaults to submitted"
        )
    return problems


def check_place_advanced_order(data: dict[str, Any]) -> list[str]:
    order = _order_of(data, "advanced_order")
    problems = []
    order_id = order.get("id") or order.get("order_id")
    if not order_id and not data.get("customer_approval_required"):
        problems.append(
            "no advanced order id and no customer_approval_required; tracked by ref id"
        )
    if order_id and not order.get("state"):
        problems.append("no state on the advanced order; it is assumed active")
    return problems


def check_cancel_equity_order(data: dict[str, Any]) -> list[str]:
    if data.get("state") or data.get("status"):
        return []
    return ["no state or status; the result reads cancel_requested"]


def _items(data: dict[str, Any], key: str, problems: list[str]) -> list[dict]:
    if key not in data:
        problems.append(f"no '{key}' list in the reply")
        return []
    items = data.get(key) or []
    if not isinstance(items, list):
        problems.append(f"'{key}' is not a list")
        return []
    return [i for i in items[:MAX_ITEMS] if isinstance(i, dict)]


def check_trade_approvals(data: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    for item in _items(data, "approvals", problems):
        if not (item.get("approval_id") or item.get("id")):
            problems.append("an approval has no approval_id or id")
        if not item.get("state"):
            problems.append("an approval has no state; it reads as pending")
        if not item.get("expires_at"):
            problems.append(
                "an approval has no expires_at; stale approvals can't be found"
            )
    return sorted(set(problems))


def check_advanced_orders(data: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    for group in _items(data, "advanced_orders", problems):
        if not group.get("id"):
            problems.append("a group has no id")
        if "ref_id" not in group:
            problems.append(
                "a group has no ref_id; a placed exit can't be matched to its plan"
            )
        if not group.get("state"):
            problems.append("a group has no state")
        legs = advanced_order_legs(group)
        if len(legs) != 2:
            problems.append(
                f"a group has {len(legs)} legs in advanced_order_links, not 2"
            )
        for leg in legs:
            if not leg.get("state"):
                problems.append("a leg has no state")
            if not (leg.get("trigger") or leg.get("stop_price") or leg.get("type")):
                problems.append(
                    "a leg has no trigger, stop_price or type; a fill can't be told "
                    "stop from take-profit"
                )
    return sorted(set(problems))


def check_pnl_trade_history(data: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    for trade in _items(data, "trades", problems):
        if not trade.get("symbol"):
            problems.append("a trade has no symbol")
        if _when(trade) is None:
            problems.append("a trade has no readable date; it can't be placed in time")
        if realized_gain(trade) is None:
            problems.append(
                "a trade has no realized gain field; it is left out of the results"
            )
    return sorted(set(problems))


CHECKS: dict[str, Callable[[dict[str, Any]], list[str]]] = {
    "place_equity_order": check_place_equity_order,
    "place_advanced_order": check_place_advanced_order,
    "cancel_equity_order": check_cancel_equity_order,
    "get_trade_approvals": check_trade_approvals,
    "get_advanced_orders": check_advanced_orders,
    "get_pnl_trade_history": check_pnl_trade_history,
}
# Tools whose list replies only count once they hold an item.
LIST_KEYS = {
    "get_trade_approvals": "approvals",
    "get_advanced_orders": "advanced_orders",
    "get_pnl_trade_history": "trades",
}


def shape(value: Any, depth: int = 0) -> Any:
    """The keys of a reply, nested, with list items merged: what a parser depends on."""
    if depth > 6:
        return "..."
    if isinstance(value, dict):
        return {k: shape(v, depth + 1) for k, v in sorted(value.items())}
    if isinstance(value, list):
        merged: dict[str, Any] = {}
        kinds = set()
        for item in value[:MAX_ITEMS]:
            s = shape(item, depth + 1)
            if isinstance(s, dict):
                merged.update(s)
            else:
                kinds.add(str(s))
        return [merged] if merged else sorted(kinds)
    return type(value).__name__


class ReplyJournal:
    """Records new reply shapes and problem replies of the checked tools."""

    def __init__(self, store: Repository):
        self.store = store
        self._seen: set[tuple[str, str]] = set()

    def __call__(self, tool: str, data: dict[str, Any]) -> None:
        check = CHECKS.get(tool)
        if check is None:
            return
        try:
            list_key = LIST_KEYS.get(tool)
            if list_key and not data.get(list_key):
                return  # an empty list says nothing about item fields
            problems = check(data)
            signature = json.dumps(shape(data), sort_keys=True)
            if not problems and (tool, signature) in self._seen:
                return
            self._seen.add((tool, signature))
            # Only the shape is kept, never the values: replies carry account
            # numbers, and the desk and triage agents read the audit log.
            self.store.audit(
                EVENT,
                tool=tool,
                problems=problems,
                shape=signature[:MAX_REPLY_CHARS],
                truncated=len(signature) > MAX_REPLY_CHARS,
            )
        except Exception:  # noqa: BLE001 - recording must never break a broker call
            return


def report(store: Repository, since: datetime | None = None) -> dict[str, Any]:
    """The recorded replies per tool; with ``since``, only those recorded from then on.

    Pass ``since`` after fixing the parser, so problems found in older replies no
    longer count.
    """
    tools: dict[str, dict[str, Any]] = {
        name: {"replies": 0, "shapes": 0, "problems": [], "last_seen": None}
        for name in CHECKS
    }
    shapes: dict[str, set[str]] = {name: set() for name in CHECKS}
    for event in store.list_audit_events():
        if event.get("event_type") != EVENT:
            continue
        if since is not None:
            when = _created(event.get("created_at"))
            if when is None or when < since:
                continue
        payload = event.get("payload") or {}
        name = payload.get("tool")
        if name not in tools:
            continue
        row = tools[name]
        row["replies"] += 1
        shapes[name].add(str(payload.get("shape")))
        row["shapes"] = len(shapes[name])
        for problem in payload.get("problems") or []:
            if problem not in row["problems"]:
                row["problems"].append(problem)
        row["last_seen"] = event.get("created_at") or row["last_seen"]
    unseen = [name for name, row in tools.items() if not row["replies"]]
    with_problems = [name for name, row in tools.items() if row["problems"]]
    return {
        "tools": tools,
        "unseen": unseen,
        "with_problems": with_problems,
        "verified": not unseen and not with_problems,
    }


def repository_from_env() -> Repository:
    import os

    from ...core.sqlite_store import SQLiteStore
    from ...ops.worker_service import default_db_path

    return SQLiteStore(os.getenv("TRADING_PLATFORM_DB_PATH", str(default_db_path())))


def _created(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Check the recorded broker replies.")
    parser.add_argument(
        "--since", help="only replies recorded on or after this date (YYYY-MM-DD)"
    )
    args = parser.parse_args(argv)
    since = (
        datetime.fromisoformat(args.since).replace(tzinfo=UTC) if args.since else None
    )
    result = report(repository_from_env(), since)
    for name, row in result["tools"].items():
        state = (
            "NO REPLY YET"
            if not row["replies"]
            else ("PROBLEMS" if row["problems"] else "ok")
        )
        print(
            f"  {state:13} {name} ({row['replies']} recorded, {row['shapes']} shapes)"
        )
        for problem in row["problems"]:
            print(f"      - {problem}")
    print("verified" if result["verified"] else "not verified yet")
    return 0 if result["verified"] else 1


if __name__ == "__main__":
    sys.exit(main())
