"""Agent credit (Phase M, docs/agent-credit.md).

Each settled research decision is scored, per role, against the alpha its holding
window delivered, scaled by the symbol's volatility. A position the decision opened
adds its realized result per unit of initial risk once it closes. The scores are
posted to an append-only ledger (``CreditEntry``), and each credit key's record
(reliability, interval, tier) is read from that ledger.

Everything is computed in code from stored prices and records. No model scores
itself.
"""

from __future__ import annotations

import logging
import math
import os
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np

from ...core.models import (
    CreditEntry,
    DecisionOutcome,
    OrderProposal,
    OrderSide,
    ProtectiveOrderStatus,
    ResearchRun,
    ResearchRunStatus,
    is_backtest_run,
    is_eval_run,
)
from ...core.store import PublishedWindow, Repository

logger = logging.getLogger(__name__)

NEW_YORK = ZoneInfo("America/New_York")

PORTFOLIO_MANAGER = "portfolio_manager"
TRADER = "trader"
RESEARCH_MANAGER = "research_manager"
ANALYST_ROLES = {
    "market_report": "market_analyst",
    "news_report": "news_analyst",
    "fundamentals_report": "fundamentals_analyst",
    "sentiment_report": "sentiment_analyst",
}
ROLES = (PORTFOLIO_MANAGER, TRADER, RESEARCH_MANAGER, *ANALYST_ROLES.values())
DEEP_ROLES = {PORTFOLIO_MANAGER, RESEARCH_MANAGER}
# Bump a role's version when its prompt changes: a new prompt is a new credit key.
PROMPT_VERSIONS = {role: "1" for role in ROLES}

DIRECTION = {"Buy": 1, "Overweight": 1, "Hold": 0, "Underweight": -1, "Sell": -1}
CONVICTION = {
    "Buy": 1.0,
    "Sell": 1.0,
    "Overweight": 0.5,
    "Underweight": 0.5,
    "Hold": 1.0,
}
SIMULATED_BROKERS = {"", "mock", "mock_robinhood", "paper"}

MODES = ("off", "observe", "prompt", "size")
TIERS = ("probation", "watch", "standard", "trusted")  # least risk first
FALLBACK_DAILY_SIGMA = 0.02  # when the history is too short to measure
MIN_SIGMA_DAYS = 20
REGIME_BAND = 0.03
BOOTSTRAP_SAMPLES = 400
INTERVAL = (10, 90)  # percentiles: an 80% interval

_RECOMMENDATION = re.compile(
    r"\*{0,2}Recommendation\*{0,2}\s*[:：]\s*\*{0,2}\s*"
    r"(Buy|Overweight|Hold|Underweight|Sell)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class CreditConfig:
    mode: str = "observe"
    dir_weight: float = 0.6
    vol_window_days: int = 60
    prior_count: float = 20.0
    half_life_days: float = 60.0
    min_decisions: float = 20.0
    pin_points: int = -150
    pin_days: int = 60
    trusted_multiplier: float = 1.0
    # tier thresholds (section 5 of the design)
    trusted_min: float = 0.15
    watch_max: float = -0.10
    probation_max: float = -0.25
    watch_multiplier: float = 0.5

    @property
    def money_weight(self) -> float:
        return 1.0 - self.dir_weight

    @classmethod
    def from_params(cls, params: dict[str, Any] | None) -> "CreditConfig":
        params = params or {}
        changes = {
            attr: params[key] for key, attr in PARAMETER_FIELDS.items() if key in params
        }
        return replace(cls(), **changes) if changes else cls()


# research parameter -> CreditConfig field
PARAMETER_FIELDS = {
    "credit_mode": "mode",
    "credit_dir_weight": "dir_weight",
    "credit_vol_window_days": "vol_window_days",
    "credit_prior_count": "prior_count",
    "credit_half_life_days": "half_life_days",
    "credit_min_decisions": "min_decisions",
    "credit_pin_points": "pin_points",
    "credit_pin_days": "pin_days",
    "credit_trusted_multiplier": "trusted_multiplier",
}
# numeric parameters and their allowed ranges; whole numbers where the field is an int
CREDIT_NUMBER_KEYS = {
    "credit_dir_weight": (0.0, 1.0),
    "credit_vol_window_days": (20, 250),
    "credit_prior_count": (1, 500),
    "credit_half_life_days": (5, 1000),
    "credit_min_decisions": (5, 1000),
    "credit_pin_points": (-1000, -50),
    "credit_pin_days": (5, 500),
    "credit_trusted_multiplier": (1.0, 1.25),
}
CREDIT_WHOLE_KEYS = {"credit_vol_window_days", "credit_pin_points", "credit_pin_days"}
CREDIT_MODE_KEY = "credit_mode"


def validate_credit_parameters(parameters: dict[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    if CREDIT_MODE_KEY in parameters:
        mode = str(parameters[CREDIT_MODE_KEY] or "").strip().lower()
        if mode not in MODES:
            raise ValueError(f"{CREDIT_MODE_KEY} must be one of {', '.join(MODES)}")
        cleaned[CREDIT_MODE_KEY] = mode
    for key, (low, high) in CREDIT_NUMBER_KEYS.items():
        if key not in parameters:
            continue
        value = parameters[key]
        if isinstance(value, bool):
            raise ValueError(f"{key} must be a number")
        value = float(value)
        if key in CREDIT_WHOLE_KEYS:
            if value != int(value):
                raise ValueError(f"{key} must be a whole number")
            value = int(value)
        if not low <= value <= high:
            raise ValueError(f"{key} must be between {low:g} and {high:g}")
        cleaned[key] = value
    return cleaned


# -- keys and calls ---------------------------------------------------------------


def credit_key(role: str, agent_id: str | None, model: str, version: str) -> str:
    parts = (role, agent_id or "-", model or "-", f"v{version}")
    return "|".join(part.replace("|", "/") for part in parts)


def split_key(key: str) -> dict[str, str]:
    role, agent_id, model, version = (key.split("|") + ["", "", "", ""])[:4]
    return {
        "role": role,
        "agent_id": agent_id,
        "model": model,
        "prompt_version": version.removeprefix("v"),
    }


def role_key(run: ResearchRun, role: str) -> str:
    model = run.deep_model if role in DEEP_ROLES else run.quick_model
    return credit_key(role, run.agent_id, model, PROMPT_VERSIONS.get(role, "1"))


def research_manager_rating(plan: str) -> str | None:
    match = _RECOMMENDATION.search(plan or "")
    return match.group(1).capitalize() if match else None


def trader_rating(proposal: dict[str, Any] | None) -> str | None:
    action = str((proposal or {}).get("action") or "").strip().capitalize()
    return action if action in ("Buy", "Hold", "Sell") else None


def analyst_leans(run: ResearchRun) -> dict[str, str]:
    """Each analyst's lean (research/credit/leans.py) as a rating, keyed by role."""
    return {
        ANALYST_ROLES[report]: lean.get("rating")
        for report, lean in (run.analyst_leans or {}).items()
        if report in ANALYST_ROLES and lean.get("rating") in DIRECTION
    }


def calls(run: ResearchRun) -> dict[str, str]:
    """The call each scored role made on a run, as a rating."""
    found: dict[str, str] = {}
    if run.rating in DIRECTION:
        found[PORTFOLIO_MANAGER] = run.rating
    if rating := trader_rating(run.trader_proposal):
        found[TRADER] = rating
    if rating := research_manager_rating(run.investment_plan):
        found[RESEARCH_MANAGER] = rating
    found.update(analyst_leans(run))
    return found


# -- scores -----------------------------------------------------------------------


def clip(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def direction_score(rating: str, z: float) -> float:
    d = DIRECTION[rating]
    if d == 0:
        return clip(0.5 - abs(z), -1.0, 0.25)
    return CONVICTION[rating] * clip(d * z, -3.0, 3.0)


def money_score(r_multiple: float) -> float:
    return clip(r_multiple, -2.0, 3.0)


def initial_risk(
    proposal: OrderProposal, entry_price: float, quantity: float
) -> float | None:
    """quantity x (entry - stop), or quantity x entry x max_loss_pct; the smaller if both."""
    plan = proposal.protection_plan
    if plan is None:
        return None
    risks = []
    if plan.stop_loss_price is not None and 0 < plan.stop_loss_price < entry_price:
        risks.append(quantity * (entry_price - plan.stop_loss_price))
    if plan.max_loss_pct is not None and plan.max_loss_pct > 0:
        risks.append(quantity * entry_price * plan.max_loss_pct / 100)
    return min(risks) if risks else None


def scope_of(run: ResearchRun, broker_mode: str | None = None) -> str:
    """Where the decision was made: the broker recorded on the run, else ``broker_mode``
    or the environment (runs made before the run recorded it)."""
    if is_backtest_run(run):
        return "backtest"
    mode = run.broker_mode
    if mode is None:
        mode = (
            broker_mode
            if broker_mode is not None
            else os.getenv("TRADING_PLATFORM_BROKER_GATEWAY", "mock")
        )
    return "paper" if mode.strip().lower() in SIMULATED_BROKERS else "live"


def _market_day(moment: datetime) -> str:
    moment = moment if moment.tzinfo else moment.replace(tzinfo=UTC)
    return moment.astimezone(NEW_YORK).date().isoformat()


# -- closed positions -------------------------------------------------------------


@dataclass
class ClosedLot:
    proposal: OrderProposal
    entry_price: float
    quantity: float
    gain: float
    closed_on: str


def closed_lots(store: Repository) -> list[ClosedLot]:
    """Filled buys matched first-in first-out against later sells and broker-held exits.

    A lot is closed once later exits on its symbol have consumed all of it. Gains are
    before fees: the platform's records don't carry them.
    """
    events: dict[str, list[tuple[datetime, str, float, float, OrderProposal | None]]]
    events = defaultdict(list)
    for proposal in store.list_proposals(limit=None):
        snapshot = (
            store.get_broker_order(proposal.execution.broker_order_id)
            if proposal.execution and proposal.execution.broker_order_id
            else None
        )
        filled = snapshot.filled_quantity if snapshot else 0.0
        price = snapshot.average_fill_price if snapshot else None
        if filled > 1e-12 and price:
            side = "buy" if proposal.side == OrderSide.BUY else "sell"
            events[proposal.symbol].append(
                (proposal.created_at, side, float(filled), float(price), proposal)
            )
        exit_order = proposal.protective_order
        if (
            exit_order is not None
            and exit_order.status
            in (
                ProtectiveOrderStatus.STOP_LOSS_FILLED,
                ProtectiveOrderStatus.TAKE_PROFIT_FILLED,
            )
            and exit_order.fill_price
        ):
            events[proposal.symbol].append(
                (
                    exit_order.updated_at,
                    "sell",
                    float(exit_order.quantity),
                    float(exit_order.fill_price),
                    None,
                )
            )
    closed: list[ClosedLot] = []
    for rows in events.values():
        rows.sort(
            key=lambda row: row[0] if row[0].tzinfo else row[0].replace(tzinfo=UTC)
        )
        lots: list[dict[str, Any]] = []
        for when, side, quantity, price, proposal in rows:
            if side == "buy":
                lots.append(
                    {
                        "proposal": proposal,
                        "price": price,
                        "qty": quantity,
                        "left": quantity,
                        "gain": 0.0,
                    }
                )
                continue
            remaining = quantity
            while remaining > 1e-9 and lots:
                lot = lots[0]
                take = min(remaining, lot["left"])
                lot["gain"] += take * (price - lot["price"])
                lot["left"] -= take
                remaining -= take
                if lot["left"] <= 1e-9:
                    closed.append(
                        ClosedLot(
                            lot["proposal"],
                            lot["price"],
                            lot["qty"],
                            lot["gain"],
                            _market_day(when),
                        )
                    )
                    lots.pop(0)
    return closed


# -- the service ------------------------------------------------------------------


@dataclass(frozen=True)
class MarketFacts:
    """Where credit reads prices: ``frame(symbol, start, end)`` gives daily bars
    (None: no volatility, sector or regime facts), and ``benchmark_for`` names a
    symbol's benchmark (None: SPY)."""

    frame: Callable[[str, str, str], Any] | None = None
    benchmark_for: Callable[[str], str] | None = None


class CreditService:
    """Posts ledger entries for settled decisions and closed positions."""

    def __init__(
        self,
        store: Repository,
        market: MarketFacts | None = None,
        config: CreditConfig | None = None,
        broker_mode: str | None = None,
    ):
        market = market or MarketFacts()
        self.store = store
        self.frame = market.frame
        self.benchmark_for = market.benchmark_for or (lambda symbol: "SPY")
        self.config = config or CreditConfig()
        self.broker_mode = broker_mode

    @classmethod
    def from_memory(
        cls, store: Repository, memory: Any, config: CreditConfig | None = None
    ):
        market = (
            MarketFacts(memory.toolkit.frame, memory.benchmark_for)
            if memory is not None
            else None
        )
        return cls(store, market, config=config)

    # -- market facts -----------------------------------------------------------

    def _closes(self, symbol: str, trade_date: str, days: int):
        if self.frame is None:
            return None
        end = (datetime.strptime(trade_date, "%Y-%m-%d") - timedelta(days=1)).strftime(
            "%Y-%m-%d"
        )
        start = (
            datetime.strptime(trade_date, "%Y-%m-%d")
            - timedelta(days=int(days * 1.6) + 10)
        ).strftime("%Y-%m-%d")
        try:
            frame = self.frame(symbol, start, end)
        except Exception:  # noqa: BLE001 - no history: the fallback is used
            return None
        if frame is None or len(frame) == 0:
            return None
        return frame.set_index("Date")["Close"].astype(float).tail(days + 1)

    def sigma(self, symbol: str, benchmark: str, trade_date: str) -> tuple[float, bool]:
        """Daily volatility of the symbol's excess return before ``trade_date``.

        Returns (sigma, measured): when the history is too short, a typical 2%.
        """
        window = self.config.vol_window_days
        stock = self._closes(symbol, trade_date, window)
        bench = self._closes(benchmark, trade_date, window)
        if stock is not None and bench is not None:
            joined = stock.to_frame("s").join(bench.to_frame("b"), how="inner")
            excess = (joined["s"].pct_change() - joined["b"].pct_change()).dropna()
            if len(excess) >= MIN_SIGMA_DAYS:
                value = float(excess.tail(window).std(ddof=1))
                if math.isfinite(value) and value > 0:
                    return value, True
        return FALLBACK_DAILY_SIGMA, False

    def regime(self, benchmark: str, trade_date: str) -> str | None:
        closes = self._closes(benchmark, trade_date, 60)
        if closes is None or len(closes) < 20:
            return None
        change = float(closes.iloc[-1] / closes.iloc[0] - 1)
        return (
            "up"
            if change > REGIME_BAND
            else "down"
            if change < -REGIME_BAND
            else "flat"
        )

    def sector(self, symbol: str, trade_date: str) -> str | None:
        as_of = datetime.combine(
            date.fromisoformat(trade_date), datetime.max.time(), tzinfo=UTC
        )
        for document in self.store.list_research_documents(
            symbol, "fundamentals", published=PublishedWindow(as_of=as_of), limit=20
        ):
            if document.title != "overview":
                continue
            for line in document.body.splitlines():
                key, sep, value = line.partition(":")
                if sep and key.strip() == "Sector" and value.strip():
                    return value.strip()
        return None

    # -- posting ----------------------------------------------------------------

    def post_pending(self) -> dict[str, int]:
        """Post entries for every settled decision and closed position not yet in the ledger."""
        if self.config.mode == "off":
            return {"direction": 0, "money": 0, "errors": 0}
        existing = {e.id for e in self.store.list_credit_entries()}
        posted = {"direction": 0, "money": 0, "errors": 0}
        runs_by_proposal = self._post_directions(existing, posted)
        self._post_money_entries(runs_by_proposal, existing, posted)
        if any(posted.values()):
            self.store.audit("credit_entries_posted", **posted)
        return posted

    def _post_directions(
        self, existing: set[str], posted: dict[str, int]
    ) -> dict[str, ResearchRun]:
        """Post direction entries for settled decisions; returns each proposal's run."""
        runs_by_proposal: dict[str, ResearchRun] = {}
        for outcome in self.store.list_decision_outcomes(limit=1_000_000):
            run = self.store.get_research_run(outcome.research_run_id)
            if run is None or is_eval_run(run):
                continue
            if run.proposal_id:
                runs_by_proposal[run.proposal_id] = run
            try:
                posted["direction"] += self._post_direction(run, outcome, existing)
            except Exception as exc:  # noqa: BLE001 - one bad record must not stop the rest
                posted["errors"] += 1
                logger.warning("credit for run %s failed: %s", run.id, exc)
        for run in self.store.list_research_runs(limit=1_000_000):
            if run.proposal_id and run.proposal_id not in runs_by_proposal:
                if run.status == ResearchRunStatus.COMPLETED and not is_eval_run(run):
                    runs_by_proposal[run.proposal_id] = run
        return runs_by_proposal

    def _post_money_entries(
        self,
        runs_by_proposal: dict[str, ResearchRun],
        existing: set[str],
        posted: dict[str, int],
    ) -> None:
        for lot in closed_lots(self.store):
            run = runs_by_proposal.get(lot.proposal.id)
            if run is None:
                continue
            try:
                posted["money"] += self._post_money(run, lot, existing)
            except Exception as exc:  # noqa: BLE001 - one bad record must not stop the rest
                posted["errors"] += 1
                logger.warning(
                    "credit for closed position %s failed: %s", lot.proposal.id, exc
                )

    def _traded(self, run: ResearchRun) -> OrderProposal | None:
        """The filled buy the run's decision opened, if any.

        Only a buy whose initial risk can be measured counts: without it no money entry
        could ever be posted, and the direction entry would keep only part of its weight.
        """
        if not run.proposal_id:
            return None
        proposal = self.store.get_proposal(run.proposal_id)
        if proposal is None or proposal.side != OrderSide.BUY:
            return None
        snapshot = (
            self.store.get_broker_order(proposal.execution.broker_order_id)
            if proposal.execution and proposal.execution.broker_order_id
            else None
        )
        if not snapshot or snapshot.filled_quantity <= 1e-12:
            return None
        price = snapshot.average_fill_price or proposal.limit_price
        if not price or not initial_risk(
            proposal, float(price), snapshot.filled_quantity
        ):
            return None
        return proposal

    def _post_direction(
        self, run: ResearchRun, outcome: DecisionOutcome, existing: set[str]
    ) -> int:
        made = calls(run)
        if not made:
            return 0
        if all(f"{run.id}:{role}:direction" in existing for role in made):
            return 0
        sigma_daily, _ = self.sigma(run.symbol, outcome.benchmark, run.trade_date)
        sigma = sigma_daily * math.sqrt(max(outcome.holding_days, 1))
        z = outcome.alpha_return / sigma
        scope = scope_of(run, self.broker_mode)
        sector = self.sector(run.symbol, run.trade_date)
        regime = self.regime(outcome.benchmark, run.trade_date)
        traded = self._traded(run)
        count = 0
        for role, rating in made.items():
            entry_id = f"{run.id}:{role}:direction"
            if entry_id in existing:
                continue
            s_dir = direction_score(rating, z)
            # the money part belongs to the Portfolio Manager, whose call opened the position
            weighted = traded is not None and role == PORTFOLIO_MANAGER
            s = (self.config.dir_weight if weighted else 1.0) * s_dir
            key = role_key(run, role)
            entry = CreditEntry(
                id=entry_id,
                kind="direction",
                key=key,
                role=role,
                agent_id=run.agent_id,
                model=split_key(key)["model"],
                prompt_version=PROMPT_VERSIONS.get(role, "1"),
                research_run_id=run.id,
                proposal_id=run.proposal_id,
                scope=scope,
                symbol=run.symbol,
                trade_date=run.trade_date,
                resolution_date=outcome.resolution_date,
                rating=rating,
                traded=weighted,
                alpha=outcome.alpha_return,
                sigma=sigma,
                z=z,
                s_dir=s_dir,
                s=s,
                points=round(100 * s),
                sector=sector,
                regime=regime,
            )
            if self.store.add_credit_entry(entry):
                existing.add(entry_id)
                count += 1
        return count

    def _post_money(self, run: ResearchRun, lot: ClosedLot, existing: set[str]) -> int:
        entry_id = f"{run.id}:{PORTFOLIO_MANAGER}:money"
        if entry_id in existing or run.rating not in DIRECTION:
            return 0
        risk = initial_risk(lot.proposal, lot.entry_price, lot.quantity)
        if not risk:
            return 0
        r_multiple = lot.gain / risk
        s_money = money_score(r_multiple)
        s = self.config.money_weight * s_money
        key = role_key(run, PORTFOLIO_MANAGER)
        entry = CreditEntry(
            id=entry_id,
            kind="money",
            key=key,
            role=PORTFOLIO_MANAGER,
            agent_id=run.agent_id,
            model=split_key(key)["model"],
            prompt_version=PROMPT_VERSIONS[PORTFOLIO_MANAGER],
            research_run_id=run.id,
            proposal_id=lot.proposal.id,
            scope=scope_of(run, self.broker_mode),
            symbol=run.symbol,
            trade_date=run.trade_date,
            resolution_date=lot.closed_on,
            rating=run.rating,
            traded=True,
            s_money=s_money,
            r_multiple=r_multiple,
            s=s,
            points=round(100 * s),
        )
        if self.store.add_credit_entry(entry):
            existing.add(entry_id)
            return 1
        return 0


# -- reading the record -----------------------------------------------------------


@dataclass
class Decision:
    run_id: str
    symbol: str
    trade_date: str
    resolution_date: str
    rating: str | None
    s: float
    points: int
    z: float | None
    alpha: float | None
    sector: str | None
    regime: str | None
    weight: float = 1.0
    entries: list[CreditEntry] = field(default_factory=list)


def _decisions(entries: Iterable[CreditEntry], as_of: str | None) -> list[Decision]:
    """One decision per run: its entries summed, known by ``as_of``."""
    grouped: dict[str, list[CreditEntry]] = defaultdict(list)
    for entry in entries:
        if as_of is None or entry.resolution_date <= as_of:
            grouped[entry.research_run_id].append(entry)
    decisions = []
    for run_id, group in grouped.items():
        direction = next((e for e in group if e.kind == "direction"), None)
        if direction is None:
            continue  # a closed trade whose call has not settled yet
        decisions.append(
            Decision(
                run_id=run_id,
                symbol=direction.symbol,
                trade_date=direction.trade_date,
                resolution_date=max(e.resolution_date for e in group),
                rating=direction.rating,
                s=sum(e.s for e in group),
                points=sum(e.points for e in group),
                z=direction.z,
                alpha=direction.alpha,
                sector=direction.sector,
                regime=direction.regime,
                entries=group,
            )
        )
    # overlapping windows on one symbol share one weight (computed now, never stored)
    by_symbol: dict[str, list[Decision]] = defaultdict(list)
    for decision in decisions:
        by_symbol[decision.symbol].append(decision)
    for group in by_symbol.values():
        for decision in group:
            window_end = min(
                e.resolution_date for e in decision.entries if e.kind == "direction"
            )
            overlapping = sum(
                1
                for other in group
                if other.trade_date <= window_end
                and decision.trade_date
                <= min(
                    e.resolution_date for e in other.entries if e.kind == "direction"
                )
            )
            decision.weight = 1.0 / max(overlapping, 1)
    return sorted(decisions, key=lambda d: (d.resolution_date, d.run_id))


def _trading_days_between(start: str, end: str) -> int:
    if end <= start:
        return 0
    return int(np.busday_count(start, end))


def _shrunk(scores: np.ndarray, weights: np.ndarray, prior: float) -> float:
    return float((weights * scores).sum() / (prior + weights.sum()))


@dataclass
class Record:
    key: str
    decisions: int
    weighted: float
    balance: int
    reliability: float
    low: float
    high: float
    tier: str
    hit_rate: float | None
    hold_rate: float | None
    by_sector: dict[str, dict[str, Any]]
    by_regime: dict[str, dict[str, Any]]
    recent: list[Decision]

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            **split_key(self.key),
            "decisions": self.decisions,
            "weighted_decisions": round(self.weighted, 2),
            "balance": self.balance,
            "reliability": round(self.reliability, 4),
            "interval": [round(self.low, 4), round(self.high, 4)],
            "tier": self.tier,
            "hit_rate": self.hit_rate,
            "hold_rate": self.hold_rate,
            "by_sector": self.by_sector,
            "by_regime": self.by_regime,
        }


def tier_for(
    reliability: float,
    interval: tuple[float, float],
    weighted: float,
    config: CreditConfig,
) -> str:
    """The tier a reliability earns: ``interval`` is its (low, high) bootstrap bounds."""
    low, high = interval
    if weighted < config.min_decisions:
        return "standard"
    if reliability <= config.probation_max and high < 0:
        return "probation"
    if reliability <= config.watch_max and high < 0:
        return "watch"
    if reliability >= config.trusted_min and low > 0:
        return "trusted"
    return "standard"


def record(
    key: str,
    entries: Iterable[CreditEntry],
    as_of: str | None = None,
    config: CreditConfig | None = None,
) -> Record:
    """The key's record from its entries known by ``as_of`` (today when None)."""
    config = config or CreditConfig()
    entries = [e for e in entries if e.key == key]
    today = as_of or datetime.now(NEW_YORK).date().isoformat()
    decisions = _decisions(entries, as_of)
    decay = 0.5 ** (1 / config.half_life_days)
    scores = np.array([d.s for d in decisions], dtype=float)
    weights = np.array(
        [
            d.weight * decay ** _trading_days_between(d.resolution_date, today)
            for d in decisions
        ],
        dtype=float,
    )
    if len(decisions):
        reliability = _shrunk(scores, weights, config.prior_count)
        rng = np.random.default_rng(0)
        picks = rng.integers(
            0, len(decisions), size=(BOOTSTRAP_SAMPLES, len(decisions))
        )
        samples = [_shrunk(scores[p], weights[p], config.prior_count) for p in picks]
        low, high = (float(np.percentile(samples, q)) for q in INTERVAL)
    else:
        reliability = low = high = 0.0
    directional = [d for d in decisions if d.rating and DIRECTION.get(d.rating)]
    hits = [
        d
        for d in directional
        if d.alpha is not None and DIRECTION[d.rating] * d.alpha > 0
    ]
    holds = [d for d in decisions if d.rating == "Hold"]

    def grouped(attr: str) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        names = sorted({getattr(d, attr) for d in decisions if getattr(d, attr)})
        for name in names:
            mask = np.array([getattr(d, attr) == name for d in decisions])
            out[name] = {
                "decisions": int(mask.sum()),
                "reliability": round(
                    _shrunk(scores[mask], weights[mask], config.prior_count), 4
                ),
            }
        return out

    weighted = float(weights.sum())
    return Record(
        key=key,
        decisions=len(decisions),
        weighted=weighted,
        balance=1000 + sum(d.points for d in decisions),
        reliability=reliability,
        low=low,
        high=high,
        tier=tier_for(reliability, (low, high), weighted, config),
        hit_rate=round(len(hits) / len(directional), 4) if directional else None,
        hold_rate=round(len(holds) / len(decisions), 4) if decisions else None,
        by_sector=grouped("sector"),
        by_regime=grouped("regime"),
        recent=decisions[-20:],
    )


def review_rates(store: Repository) -> dict[str, dict[str, int]]:
    """Completed runs per Portfolio Manager key: how many were rated and how many held at REVIEW."""
    counts: dict[str, dict[str, int]] = defaultdict(lambda: {"rated": 0, "review": 0})
    for run in store.list_research_runs(limit=1_000_000):
        if run.status != ResearchRunStatus.COMPLETED or is_eval_run(run):
            continue
        bucket = counts[role_key(run, PORTFOLIO_MANAGER)]
        bucket["rated" if run.rating in DIRECTION else "review"] += 1
    return counts


def leaderboard(
    store: Repository,
    scope: str = "decisions",
    as_of: str | None = None,
    config: CreditConfig | None = None,
) -> list[dict[str, Any]]:
    """Every credit key's record. ``decisions`` covers live and paper; ``backtest`` the backtests."""
    wanted = {"backtest"} if scope == "backtest" else {"live", "paper"}
    entries = [e for e in store.list_credit_entries() if e.scope in wanted]
    keys = sorted({e.key for e in entries})
    reviews = review_rates(store)
    rows = []
    for key in keys:
        row = record(key, entries, as_of, config).as_dict()
        if row["role"] == PORTFOLIO_MANAGER and key in reviews:
            counts = reviews[key]
            total = counts["rated"] + counts["review"]
            row["review_rate"] = round(counts["review"] / total, 4) if total else None
        rows.append(row)
    return sorted(rows, key=lambda r: (r["role"], -r["reliability"]))


def ledger(store: Repository, key: str, limit: int = 200) -> list[dict[str, Any]]:
    entries = [e for e in store.list_credit_entries() if e.key == key]
    return [e.model_dump(mode="json") for e in entries[-limit:]][::-1]


class CreditQueryError(ValueError):
    """A credit query's scope or date is not one the ledger can answer."""


def credit_overview(
    store: Repository, scope: str = "decisions", as_of: str | None = None
) -> dict[str, Any]:
    """Every credit key's record for ``scope`` with the tier in force per key.

    Raises ``CreditQueryError`` for an unknown scope or an ``as_of`` that is not YYYY-MM-DD."""
    from ..parameters import active_research_parameters

    if scope not in ("decisions", "backtest"):
        raise CreditQueryError("scope must be decisions or backtest")
    if as_of is not None:
        try:
            date.fromisoformat(as_of)
        except ValueError as exc:
            raise CreditQueryError("as_of must be YYYY-MM-DD") from exc
    params, _ = active_research_parameters(store)
    config = CreditConfig.from_params(params)
    return {
        "mode": config.mode,
        "scope": scope,
        "as_of": as_of,
        "agents": leaderboard(store, scope, as_of, config),
        # The tier in force per Portfolio Manager key (credit_mode size), with any pending raise.
        "tiers": {s.key: s.model_dump(mode="json") for s in store.list_credit_tiers()},
    }


def credit_summary(store: Repository, day: date) -> dict[str, Any]:
    """The daily review's credit line: entries posted that day, tiers, and review-rate flags."""
    rows = leaderboard(store, as_of=day.isoformat())
    day_iso = day.isoformat()
    posted = [
        e
        for e in store.list_credit_entries()
        if e.scope != "backtest" and _market_day(e.created_at) == day_iso
    ]
    rates = [r["review_rate"] for r in rows if r.get("review_rate") is not None]
    average = sum(rates) / len(rates) if rates else None
    flags = [
        f"{r['key']} held {r['review_rate']:.0%} of its runs at REVIEW "
        f"(platform average {average:.0%})"
        for r in rows
        if average is not None
        and r.get("review_rate") is not None
        and r["review_rate"] > max(2 * average, 0.2)
    ]
    return {
        "keys": len(rows),
        "entries_posted": len(posted),
        "points_posted": sum(e.points for e in posted),
        "tiers": dict(sorted(Counter(r["tier"] for r in rows).items())),
        "flags": flags,
    }
