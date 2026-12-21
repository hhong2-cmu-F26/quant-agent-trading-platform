"""Point-in-time US liquidity and 12-1 momentum factors over stored daily bars."""

from collections import defaultdict
from datetime import timedelta, date
from math import ceil, isfinite
from statistics import fmean
from pydantic import BaseModel, Field, ConfigDict

from .fills import Costs, adjusted
from ..core.market_data import FeatureEngine
from ..data.market_calendar import is_trading_day
from ..trading.risk import RiskLimits

STRATEGY = "ranked_momentum_us_v1"


class UniverseConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    symbols: list[str] = Field(default_factory=list)
    top_n: int = Field(default=500, ge=1, le=500)
    min_price: float = Field(default=5, ge=0)
    max_volatility: float = Field(default=0.6, gt=0)
    costs: Costs = Costs()


class RankedConfig(UniverseConfig):
    start: date
    end: date
    starting_cash: float = Field(default=100000, gt=0)


def previous(day):
    day -= timedelta(days=1)
    while not is_trading_day(day):
        day -= timedelta(days=1)
    return day


def rebalance(day):
    return is_trading_day(day) and previous(day).month != day.month


def history(store, config, end):
    symbols = {s.strip().upper() for s in config.symbols}
    data = defaultdict(dict)
    for bar in store.market_history():
        s = bar.symbol.upper()
        d = bar.timestamp.date()
        if d > end or (symbols and s not in symbols | {"SPY"}):
            continue
        if d in data[s]:
            raise ValueError("ranked momentum requires one daily bar per session")
        if all(
            isfinite(x) and x > 0 for x in (bar.open, bar.high, bar.low, bar.close)
        ) and isfinite(bar.volume):
            data[s][d] = bar
    return data


def factors(data, day, cfg, policy=None):
    days = []
    for _ in range(253):
        day = previous(day)
        days.append(day)
    blocked = set()
    floor = cfg.min_price
    if policy:
        u = policy.universe
        blocked = {s.upper() for s in policy.restricted_symbols + u.excluded_symbols}
        floor = max(floor, u.min_price)
    liquid = []
    for s, rows in data.items():
        if s == "SPY" or s in blocked or any(d not in rows for d in days[:20]):
            continue
        recent = [rows[d] for d in days[:20]]
        if recent[0].close < floor or any(b.volume <= 0 for b in recent):
            continue
        if policy and not _eligible(rows, days, policy.universe):
            continue
        liquid.append((s, fmean(b.close * b.volume for b in recent)))
    return _rank(data, days, cfg, liquid)


def _rank(data, days, cfg, liquid):
    result = []
    for s, adv in sorted(liquid, key=lambda x: (-x[1], x[0]))[: cfg.top_n]:
        if any(d not in data[s] for d in days):
            continue
        bars = adjusted([data[s][d] for d in reversed(days)])
        features = FeatureEngine().build_snapshot(bars[-20:])
        if features.warnings or features.realized_volatility > cfg.max_volatility:
            continue
        result.append(
            dict(
                symbol=s,
                adv=adv,
                price=bars[-1].close,
                momentum=bars[-22].close / bars[0].close - 1,
            )
        )
    result.sort(key=lambda x: (-x["momentum"], x["symbol"]))
    for rank, row in enumerate(result, 1):
        row["rank"] = rank
    return result


def _eligible(rows, days, rules):
    selected = days[: rules.lookback_days]
    return (
        all(d in rows for d in selected)
        and fmean(rows[d].close * rows[d].volume for d in selected)
        >= rules.min_average_daily_dollar_volume
    )


def targets(rows, equity, policy):
    count = ceil(len(rows) / 10)
    if not count or (policy and "equity" not in policy.allowed_instruments):
        return {}
    limits = RiskLimits()
    gross = min(equity, policy.max_total_exposure if policy else equity)
    per = min(
        gross / count,
        limits.max_symbol_position_notional,
        equity * limits.max_symbol_equity_pct / 100,
    )
    return {r["symbol"]: int(per / r["price"]) for r in rows[:count]}


def orders(data, day, book, rows):
    desired = targets(rows, book.equity, book.policy)
    positions = book.portfolio.positions
    result = []
    limits = RiskLimits()
    for s in sorted(set(desired) | set(positions)):
        if book.policy and s in {v.upper() for v in book.policy.restricted_symbols}:
            continue
        last = data.get(s, {}).get(previous(day))
        if not last:
            continue
        delta = desired.get(s, 0) - (positions[s].quantity if s in positions else 0)
        if delta:
            price = round(last.close * (1.002 if delta > 0 else 0.998), 2)
            cap = int(limits.max_order_notional / price)
            delta = max(-cap, min(delta, cap))
            if delta:
                result.append(
                    (
                        s,
                        max(-limits.max_quantity, min(delta, limits.max_quantity)),
                        price,
                    )
                )
    return sorted(result, key=lambda x: x[1] > 0)
