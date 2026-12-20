"""NYSE full-day holidays, computed from the exchange's rules.

The rules: New Year's Day, Martin Luther King Jr. Day, Washington's Birthday,
Good Friday, Memorial Day, Juneteenth (from 2022), Independence Day, Labor Day,
Thanksgiving and Christmas. A holiday on Saturday closes the Friday before and
one on Sunday the Monday after, except that New Year's Day on a Saturday closes
nothing (the exchange stays open on December 31).

Unscheduled closures (a national day of mourning, a storm) can't be computed;
list them in ``TRADING_PLATFORM_MARKET_CLOSED_DATES`` (comma-separated dates).
The scheduler uses the regular US equity half days and optional extra early closes.
"""

from __future__ import annotations

import logging
import os
from datetime import date, timedelta
from functools import lru_cache

logger = logging.getLogger(__name__)


def easter(year: int) -> date:
    """Gregorian Easter Sunday (the anonymous algorithm)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = (h + l - 7 * m + 114) % 31 + 1
    return date(year, month, day)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    last = date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _observed(day: date) -> date:
    if day.weekday() == 5:
        return day - timedelta(days=1)
    if day.weekday() == 6:
        return day + timedelta(days=1)
    return day


@lru_cache(maxsize=64)
def nyse_holidays(year: int) -> frozenset[date]:
    days = {
        _nth_weekday(year, 1, 0, 3),  # Martin Luther King Jr. Day
        _nth_weekday(year, 2, 0, 3),  # Washington's Birthday
        easter(year) - timedelta(days=2),  # Good Friday
        _last_weekday(year, 5, 0),  # Memorial Day
        _observed(date(year, 7, 4)),  # Independence Day
        _nth_weekday(year, 9, 0, 1),  # Labor Day
        _nth_weekday(year, 11, 3, 4),  # Thanksgiving
        _observed(date(year, 12, 25)),  # Christmas
    }
    new_year = date(year, 1, 1)
    if new_year.weekday() != 5:  # a Saturday New Year's closes nothing
        days.add(_observed(new_year))
    if year >= 2022:
        days.add(_observed(date(year, 6, 19)))  # Juneteenth
    return frozenset(days)


def extra_closures() -> set[date]:
    """The closures listed in the environment; an entry that isn't a date is logged and skipped,
    so one typo can't stop every scheduler tick."""
    raw = os.getenv("TRADING_PLATFORM_MARKET_CLOSED_DATES", "")
    closed = set()
    for part in raw.split(","):
        if not part.strip():
            continue
        try:
            closed.add(date.fromisoformat(part.strip()))
        except ValueError:
            logger.warning(
                "TRADING_PLATFORM_MARKET_CLOSED_DATES: %r is not a YYYY-MM-DD date; ignored",
                part.strip(),
            )
    return closed


def is_trading_day(day: date) -> bool:
    return (
        day.weekday() < 5
        and day not in nyse_holidays(day.year)
        and day not in extra_closures()
    )


def close_hour(day: date) -> int:
    """New York equity session close on a trading day."""
    thanksgiving = _nth_weekday(day.year, 11, 3, 4)
    extra = os.getenv("TRADING_PLATFORM_EARLY_CLOSE_DATES", "").split(",")
    if (day.month, day.day) in {(7, 3), (12, 24)} or day == thanksgiving + timedelta(
        days=1
    ):
        return 13
    return 13 if day.isoformat() in {d.strip() for d in extra} else 16


def first_session(day: date) -> bool:
    return is_trading_day(day) and not any(
        is_trading_day(day.replace(day=n)) for n in range(1, day.day)
    )
