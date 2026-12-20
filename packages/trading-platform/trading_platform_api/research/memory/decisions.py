"""Decision memory: settle past research decisions against a benchmark, reflect on
them, and feed the lessons known by a run's date back into that run."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from ...data.market_calendar import close_hour
from ...data.symbols import normalize_symbol
from ...core.models import (
    DecisionOutcome,
    ResearchRun,
    ResearchRunStatus,
    is_backtest_run,
    is_eval_run,
)
from ...core.store import Repository
from ..llm.budget import REFLECTION_USAGE_EVENT, BudgetExceeded, RunGuard, budget_day
from ..tools.market_tools import MarketDataToolkit

logger = logging.getLogger(__name__)

TRADEABLE = {"Buy", "Overweight", "Hold", "Underweight", "Sell"}


@dataclass(frozen=True)
class Performance:
    """How a decision did over its holding window, against its benchmark."""

    raw_return: float
    alpha: float
    benchmark: str
    holding_days: int


NEW_YORK = ZoneInfo("America/New_York")


def read_after_close(run: ResearchRun) -> bool:
    """Whether ``run`` could have read news published after its trade date's close.

    A run reads its tools until it completes. Without a completion time, nothing
    proves it finished before the close, so it is treated as having read past it.
    """
    day = datetime.strptime(run.trade_date, "%Y-%m-%d").date()
    close = datetime.combine(day, time(close_hour(day)), tzinfo=NEW_YORK)
    return run.completed_at is None or run.completed_at >= close


class Reflector:
    def __init__(self, llm: Any):
        self.llm = llm

    @staticmethod
    def system_prompt(holding_days: int) -> str:
        return (
            "You are a trading analyst reviewing your own past decision now that the outcome is known.\n"
            f"The outcome covers {holding_days} trading days after the close the position was entered at, "
            "which may be shorter than the horizon the decision was written for.\n"
            "Write exactly 2-4 sentences of plain prose (no bullets, no headers, no markdown).\n\n"
            "Cover in order:\n"
            f"1. What the {holding_days}-day alpha shows about the directional call (cite the figure), "
            "and say so plainly if the window is too short to judge the thesis.\n"
            "2. Which part of the investment thesis this window supports or undercuts.\n"
            "3. One concrete lesson to apply to the next similar analysis.\n\n"
            "Be specific and terse. Your output will be stored verbatim and re-read by future analysts."
        )

    def reflect(
        self, decision: str, result: Performance, guard: RunGuard | None = None
    ) -> str:
        raw_return, alpha = result.raw_return, result.alpha
        benchmark, holding_days = result.benchmark, result.holding_days
        messages = [
            ("system", self.system_prompt(holding_days)),
            (
                "human",
                f"Raw return over {holding_days} trading days: {raw_return:+.1%}\n"
                f"Alpha vs {benchmark}: {alpha:+.1%}\n\nFinal Decision:\n{decision}",
            ),
        ]
        config = {"callbacks": [guard]} if guard else None
        return str(self.llm.invoke(messages, config=config).content).strip()


# Trading days a decision is held before it is settled.
HOLDING_DAYS = 5
# Lessons recalled for a run: same-symbol decisions in full, others' reflections.
SAME_SYMBOL_LESSONS = 5
CROSS_SYMBOL_LESSONS = 3

# a ticker's exchange suffix picks its regional index; no suffix means US (SPY).
BENCHMARK_MAP = {
    ".NS": "^NSEI",
    ".BO": "^BSESN",
    ".T": "^N225",
    ".TW": "^TWII",
    ".TWO": "^TWII",
    ".KS": "^KS11",
    ".KQ": "^KQ11",
    ".HK": "^HSI",
    ".SI": "^STI",
    ".L": "^FTSE",
    ".DE": "^GDAXI",
    ".PA": "^FCHI",
    ".AS": "^AEX",
    ".SW": "^SSMI",
    ".MI": "FTSEMIB.MI",
    ".TO": "^GSPTSE",
    ".AX": "^AXJO",
    ".SS": "000001.SS",
    ".SZ": "399001.SZ",
    ".SA": "^BVSP",
    "": "SPY",
}


# Exchanges whose codes always contain a digit (Tokyo: 7203.T, 130A.T). A
# letters-only base with one of these one-letter suffixes is a US share class
# (as BRK.B is), not a listing on that exchange.
_DIGIT_CODE_SUFFIXES = frozenset({".T"})


def _is_us_share_class(symbol: str, suffix: str) -> bool:
    base = symbol[: -len(suffix)]
    return suffix.upper() in _DIGIT_CODE_SUFFIXES and base.isalpha()


def resolve_benchmark(
    symbol: str,
    explicit: str | None = None,
    benchmark_map: dict[str, str] | None = None,
) -> str:
    """The index a decision on ``symbol`` is scored against.

    ``explicit`` (or ``TRADING_PLATFORM_BENCHMARK``) overrides everything; otherwise the
    longest matching exchange suffix wins, and anything unmatched (including US tickers
    with dots such as BRK.B, and letters-only bases on a digit-code exchange such as
    ABC.T) takes the no-suffix entry. London (.L) tickers are letters too, so a US
    class L can't be told apart; pass ``explicit`` for one. Returns are compared as
    percentages, each in its own currency.
    """
    explicit = explicit or os.getenv("TRADING_PLATFORM_BENCHMARK") or None
    if explicit:
        return normalize_symbol(explicit)
    mapping = BENCHMARK_MAP if benchmark_map is None else benchmark_map
    upper = normalize_symbol(symbol) if symbol.strip() else ""
    for suffix in sorted((k for k in mapping if k), key=len, reverse=True):
        if upper.endswith(suffix.upper()) and not _is_us_share_class(upper, suffix):
            return mapping[suffix]
    return mapping.get("", "SPY")


class DecisionMemory:
    def __init__(
        self,
        store: Repository,
        toolkit: MarketDataToolkit,
        reflector_factory: Callable[[], Reflector],
        guard_factory: Callable[[], RunGuard] | None = None,
    ):
        self.store = store
        self.toolkit = toolkit
        self._reflector_factory = reflector_factory
        self._reflector: Reflector | None = None
        # Defaults; a caller tunes them by setting the attributes.
        self.holding_days = HOLDING_DAYS
        self.explicit_benchmark: str | None = None
        self.benchmark_map: dict[str, str] | None = None
        self._guard_factory = guard_factory

    @property
    def reflector(self) -> Reflector:
        if self._reflector is None:
            self._reflector = self._reflector_factory()
        return self._reflector

    @property
    def benchmark(self) -> str:
        """The US benchmark (or the explicit override), as a label for reports."""
        return resolve_benchmark("", self.explicit_benchmark, self.benchmark_map)

    def benchmark_for(self, symbol: str) -> str:
        return resolve_benchmark(symbol, self.explicit_benchmark, self.benchmark_map)

    # -- settle -------------------------------------------------------------------

    def returns(
        self, symbol: str, trade_date: str, *, after_close: bool = True
    ) -> tuple[float, float, str, str] | None:
        """(raw return, benchmark return, resolution date, entry date) once the window
        has traded, else None.

        A run that could have read news published after ``trade_date``'s close (a
        replay, or a run finished after the close) is entered at the first close
        after ``trade_date``: scoring it from that day's close would reward lookahead
        (upstream TradingAgents #1518). A run finished before the close, such as the
        pre-open cycle, is entered at ``trade_date``'s own close, the session its
        order trades in (``after_close=False``).
        """
        start = datetime.strptime(trade_date, "%Y-%m-%d")
        # holding_days counts sessions after the entry session: ask for the calendar
        # span they occupy (about 7 for every 5) plus a week for holidays.
        end = (
            start + timedelta(days=round((self.holding_days + 1) * 7 / 5) + 7)
        ).strftime("%Y-%m-%d")
        stock = self.toolkit.frame(symbol, trade_date, end)
        if after_close:
            stock = stock[stock["Date"] > trade_date].reset_index(drop=True)
        if len(stock) <= self.holding_days:
            return None  # the full holding window has not traded yet
        entry_date, exit_date = (
            stock["Date"].iloc[0],
            stock["Date"].iloc[self.holding_days],
        )
        bench = self.toolkit.frame(
            self.benchmark_for(symbol),
            (start - timedelta(days=7)).strftime("%Y-%m-%d"),
            end,
        )
        if (
            bench.empty
            or bench["Date"].iloc[0] > entry_date
            or bench["Date"].iloc[-1] < exit_date
        ):
            return None

        def close_asof(frame, day):
            return float(frame[frame["Date"] <= day]["Close"].iloc[-1])

        raw = float(stock["Close"].iloc[self.holding_days] / stock["Close"].iloc[0] - 1)
        bench_ret = close_asof(bench, exit_date) / close_asof(bench, entry_date) - 1
        return raw, bench_ret, exit_date, entry_date

    def pending_runs(self, symbol: str | None = None) -> list[ResearchRun]:
        runs = [
            r
            for r in self.store.list_research_runs(symbol=symbol, limit=10_000)
            if r.status == ResearchRunStatus.COMPLETED
            and r.rating in TRADEABLE
            and not is_eval_run(r)
        ]
        return [r for r in runs if self.store.get_decision_outcome(r.id) is None]

    def settle_pending(
        self, symbol: str | None = None, *, guard: RunGuard | None = None
    ) -> list[DecisionOutcome]:
        if guard is not None or self._guard_factory is None:
            return self._settle_pending(symbol, guard)
        budget_date = budget_day()
        standalone_guard = self._guard_factory()
        try:
            return self._settle_pending(symbol, standalone_guard)
        finally:
            if standalone_guard.calls:
                self.store.audit(
                    REFLECTION_USAGE_EVENT,
                    budget_date=budget_date,
                    symbol=symbol,
                    **standalone_guard.usage(),
                )

    def _settle_pending(
        self, symbol: str | None, guard: RunGuard | None
    ) -> list[DecisionOutcome]:
        settled = []
        for run in self.pending_runs(symbol):
            try:
                if guard:
                    guard.check()
                result = self.returns(
                    run.symbol, run.trade_date, after_close=read_after_close(run)
                )
                if result is None:
                    continue
                raw, bench_ret, resolution_date, entry_date = result
                alpha = raw - bench_ret
                benchmark = self.benchmark_for(run.symbol)
                reflection = self.reflector.reflect(
                    run.final_decision,
                    Performance(raw, alpha, benchmark, self.holding_days),
                    guard,
                )
            except BudgetExceeded:
                break
            except Exception as exc:  # noqa: BLE001 - stays pending, retried next time
                logger.warning(
                    "could not settle %s %s: %s", run.symbol, run.trade_date, exc
                )
                continue
            outcome = self.store.save_decision_outcome(
                DecisionOutcome(
                    research_run_id=run.id,
                    symbol=run.symbol,
                    trade_date=run.trade_date,
                    rating=run.rating,
                    benchmark=benchmark,
                    holding_days=self.holding_days,
                    raw_return=raw,
                    benchmark_return=bench_ret,
                    alpha_return=alpha,
                    resolution_date=resolution_date,
                    entry_date=entry_date,
                    reflection=reflection,
                )
            )
            self.store.audit(
                "research_decision_settled",
                research_run_id=run.id,
                symbol=run.symbol,
                rating=run.rating,
                raw_return=raw,
                alpha_return=alpha,
                resolution_date=resolution_date,
            )
            settled.append(outcome)
        return settled

    # -- recall -------------------------------------------------------------------

    def _lesson_visible(self, outcome: DecisionOutcome, agent_id: str | None) -> bool:
        run = self.store.get_research_run(outcome.research_run_id)
        if run is None or not is_backtest_run(run):
            return True
        return run.agent_id == agent_id

    def past_context(
        self,
        symbol: str,
        as_of: str | None = None,
        agent_id: str | None = None,
    ) -> str:
        """Lessons whose outcome was known by ``as_of``: same-symbol decisions in full, others' reflections.

        A backtest's simulated decisions teach only that backtest's later cells
        (``agent_id``), never a live run or another backtest.
        """
        outcomes = self.store.list_decision_outcomes(limit=10_000)
        if as_of is not None:
            outcomes = [o for o in outcomes if o.resolution_date <= as_of]
        seen, same, cross = set(), [], []
        for outcome in outcomes:  # newest resolution first
            key = (outcome.symbol, outcome.trade_date)
            if key in seen:
                continue
            if not self._lesson_visible(outcome, agent_id):
                continue
            seen.add(key)
            if outcome.symbol == symbol.upper() and len(same) < SAME_SYMBOL_LESSONS:
                same.append(outcome)
            elif outcome.symbol != symbol.upper() and len(cross) < CROSS_SYMBOL_LESSONS:
                cross.append(outcome)
        if not same and not cross:
            return ""
        parts = []
        if same:
            parts.append(f"Past analyses of {symbol.upper()} (most recent first):")
            parts += [
                f"[{o.trade_date} | {o.rating} | raw {o.raw_return:+.1%} | alpha {o.alpha_return:+.1%} "
                f"over {o.holding_days}d]\n{o.reflection}"
                for o in same
            ]
        if cross:
            parts.append("Recent cross-ticker lessons:")
            parts += [
                f"[{o.symbol} {o.trade_date} | {o.rating} | alpha {o.alpha_return:+.1%}] {o.reflection}"
                for o in cross
            ]
        return "\n\n".join(parts)
