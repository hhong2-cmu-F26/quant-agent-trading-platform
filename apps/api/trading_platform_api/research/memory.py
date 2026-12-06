# Adapted from TradingAgents tradingagents/memory/{settlement,reflection,log}.py
# (Apache-2.0, upstream 8b22d43). Modified for quant-agent-trading-platform:
# outcomes live in the repository and prices come from stored bars.
# See third_party/README.md.
"""Decision memory: settle past research decisions against a benchmark, reflect on
them, and feed the lessons known by a run's date back into that run."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from ..models import DecisionOutcome, ResearchRun, ResearchRunStatus
from ..store import Repository
from .market_tools import MarketDataToolkit

logger = logging.getLogger(__name__)

TRADEABLE = {"Buy", "Overweight", "Hold", "Underweight", "Sell"}


class Reflector:
    def __init__(self, llm: Any):
        self.llm = llm

    @staticmethod
    def system_prompt(holding_days: int) -> str:
        return (
            "You are a trading analyst reviewing your own past decision now that the outcome is known.\n"
            f"The outcome covers {holding_days} trading days after the analysis date, "
            "which may be shorter than the horizon the decision was written for.\n"
            "Write exactly 2-4 sentences of plain prose (no bullets, no headers, no markdown).\n\n"
            "Cover in order:\n"
            f"1. What the {holding_days}-day alpha shows about the directional call (cite the figure), "
            "and say so plainly if the window is too short to judge the thesis.\n"
            "2. Which part of the investment thesis this window supports or undercuts.\n"
            "3. One concrete lesson to apply to the next similar analysis.\n\n"
            "Be specific and terse. Your output will be stored verbatim and re-read by future analysts."
        )

    def reflect(self, decision: str, raw_return: float, alpha: float, benchmark: str, holding_days: int) -> str:
        messages = [
            ("system", self.system_prompt(holding_days)),
            ("human", f"Raw return over {holding_days} trading days: {raw_return:+.1%}\n"
                      f"Alpha vs {benchmark}: {alpha:+.1%}\n\nFinal Decision:\n{decision}"),
        ]
        return str(self.llm.invoke(messages).content).strip()


class DecisionMemory:
    def __init__(self, store: Repository, toolkit: MarketDataToolkit, reflector_factory: Callable[[], Reflector],
                 holding_days: int = 5, benchmark: str = "SPY"):
        self.store = store
        self.toolkit = toolkit
        self._reflector_factory = reflector_factory
        self._reflector: Reflector | None = None
        self.holding_days = holding_days
        self.benchmark = benchmark

    @property
    def reflector(self) -> Reflector:
        if self._reflector is None:
            self._reflector = self._reflector_factory()
        return self._reflector

    # -- settle -------------------------------------------------------------------

    def returns(self, symbol: str, trade_date: str) -> tuple[float, float, str] | None:
        """(raw return, benchmark return, resolution date) once the window has traded, else None."""
        start = datetime.strptime(trade_date, "%Y-%m-%d")
        end = (start + timedelta(days=round(self.holding_days * 7 / 5) + 7)).strftime("%Y-%m-%d")
        stock = self.toolkit.frame(symbol, trade_date, end)
        if len(stock) <= self.holding_days:
            return None  # the full holding window has not traded yet
        entry_date, exit_date = stock["Date"].iloc[0], stock["Date"].iloc[self.holding_days]
        bench = self.toolkit.frame(self.benchmark, (start - timedelta(days=7)).strftime("%Y-%m-%d"), end)
        if bench.empty or bench["Date"].iloc[0] > entry_date or bench["Date"].iloc[-1] < exit_date:
            return None

        def close_asof(frame, day):
            return float(frame[frame["Date"] <= day]["Close"].iloc[-1])

        raw = float(stock["Close"].iloc[self.holding_days] / stock["Close"].iloc[0] - 1)
        bench_ret = close_asof(bench, exit_date) / close_asof(bench, entry_date) - 1
        return raw, bench_ret, exit_date

    def pending_runs(self, symbol: str | None = None) -> list[ResearchRun]:
        runs = [r for r in self.store.list_research_runs(symbol=symbol, limit=10_000)
                if r.status == ResearchRunStatus.COMPLETED and r.rating in TRADEABLE]
        return [r for r in runs if self.store.get_decision_outcome(r.id) is None]

    def settle_pending(self, symbol: str | None = None) -> list[DecisionOutcome]:
        settled = []
        for run in self.pending_runs(symbol):
            try:
                result = self.returns(run.symbol, run.trade_date)
                if result is None:
                    continue
                raw, bench_ret, resolution_date = result
                alpha = raw - bench_ret
                reflection = self.reflector.reflect(run.final_decision, raw, alpha, self.benchmark,
                                                    self.holding_days)
            except Exception as exc:  # noqa: BLE001 - stays pending, retried next time
                logger.warning("could not settle %s %s: %s", run.symbol, run.trade_date, exc)
                continue
            outcome = self.store.save_decision_outcome(DecisionOutcome(
                research_run_id=run.id, symbol=run.symbol, trade_date=run.trade_date, rating=run.rating,
                benchmark=self.benchmark, holding_days=self.holding_days, raw_return=raw,
                benchmark_return=bench_ret, alpha_return=alpha, resolution_date=resolution_date,
                reflection=reflection))
            self.store.audit("research_decision_settled", research_run_id=run.id, symbol=run.symbol,
                             rating=run.rating, raw_return=raw, alpha_return=alpha,
                             resolution_date=resolution_date)
            settled.append(outcome)
        return settled

    # -- recall -------------------------------------------------------------------

    def past_context(self, symbol: str, as_of: str | None = None, n_same: int = 5, n_cross: int = 3) -> str:
        """Lessons whose outcome was known by ``as_of``: same-symbol decisions in full, others' reflections."""
        outcomes = self.store.list_decision_outcomes(limit=10_000)
        if as_of is not None:
            outcomes = [o for o in outcomes if o.resolution_date <= as_of]
        seen, same, cross = set(), [], []
        for outcome in outcomes:  # newest resolution first
            key = (outcome.symbol, outcome.trade_date)
            if key in seen:
                continue
            seen.add(key)
            if outcome.symbol == symbol.upper() and len(same) < n_same:
                same.append(outcome)
            elif outcome.symbol != symbol.upper() and len(cross) < n_cross:
                cross.append(outcome)
        if not same and not cross:
            return ""
        parts = []
        if same:
            parts.append(f"Past analyses of {symbol.upper()} (most recent first):")
            parts += [f"[{o.trade_date} | {o.rating} | raw {o.raw_return:+.1%} | alpha {o.alpha_return:+.1%} "
                      f"over {o.holding_days}d]\n{o.reflection}" for o in same]
        if cross:
            parts.append("Recent cross-ticker lessons:")
            parts += [f"[{o.symbol} {o.trade_date} | {o.rating} | alpha {o.alpha_return:+.1%}] {o.reflection}"
                      for o in cross]
        return "\n\n".join(parts)
