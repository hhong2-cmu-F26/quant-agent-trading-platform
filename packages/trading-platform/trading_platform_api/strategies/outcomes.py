"""Five-session directional outcomes and the strategy breakdown for one market review."""

from collections import Counter
from datetime import date, timedelta
from ..data.market_calendar import is_trading_day, close_hour
from ..core.models import utc_now
from ..ops.automation import NY
from ..ops.observations import ObservationService
from ..ops.screen import end_day
from .fills import adjusted, Costs
from .registry import registry


def _settle(store, o, day):
    if (
        o.trigger_kind not in ("shadow", "veto")
        or o.follow_up
        or o.evidence.get("side") not in ("buy", "sell")
    ):
        return
    try:
        start = date.fromisoformat(o.evidence["day"])
        end = end_day(start)
    except (KeyError, ValueError, TypeError, OverflowError):
        return
    now = utc_now().astimezone(NY)
    if end > min(day, now.date()) or (end == now.date() and now.hour < close_hour(end)):
        return
    rows = [
        b
        for b in store.list_price_bars(o.symbol, limit=None)
        if start <= b.timestamp.date() <= end
    ]
    dates = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    if [b.timestamp.date() for b in rows] != [d for d in dates if is_trading_day(d)]:
        return
    prices = adjusted(rows)
    if not prices or prices[0].close <= 0:
        return
    direction = 1 if o.evidence["side"] == "buy" else -1
    value = (
        prices[-1].close / prices[0].close - 1
    ) * direction - 2 * Costs().bps / 10000
    result = dict(
        end=end.isoformat(), return_pct=100 * value, round_trip_bps=2 * Costs().bps
    )
    if o.trigger_kind == "veto":
        result.update(
            foregone_pct=100 * max(0, value), avoided_pct=100 * max(0, -value)
        )
    ObservationService(store).update_follow_up(o.id, result)


def breakdown(store, day, proposals, observations):
    entries = registry(store).entries
    result = {
        sid: dict(orders=Counter(), observations=Counter())
        for sid in [*entries, "manual"]
    }
    for p in proposals:
        sid = p.strategy_id or "manual"
        if sid in result and p.created_at.astimezone(NY).date() == day:
            result[sid]["orders"][p.status.value] += 1
    for o in observations:
        if o.strategy_id in entries:
            _settle(store, o, day)
            if o.evidence.get("day") == day.isoformat():
                result[o.strategy_id]["observations"][o.trigger_kind] += 1
    return {"us_equity": result}
