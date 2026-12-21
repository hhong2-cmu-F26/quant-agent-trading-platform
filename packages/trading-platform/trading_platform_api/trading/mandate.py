"""Operator-owned US equity limits. A database holds one trading account."""

from __future__ import annotations

import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import timedelta
from math import isfinite
from pathlib import Path
from threading import RLock
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from ..broker.halt import TradingHalted
from ..core.models import OrderSide, OrderType, ProposalStatus, utc_now
from ..data.files import locked
from ..data.market_calendar import is_trading_day

NY = ZoneInfo("America/New_York")
_MEMORY_LOCK = RLock()
_active = ContextVar("mandate_authorization", default=None)


class MandateRefusal(ValueError):
    """The ordinary order was refused before broker dispatch."""


class Policy(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        allow_inf_nan=False,
        str_strip_whitespace=True,
    )


class Universe(Policy):
    min_price: float = Field(ge=0)
    min_average_daily_dollar_volume: float = Field(ge=0)
    lookback_days: int = Field(default=20, ge=1, le=252)
    excluded_symbols: tuple[str, ...] = ()


class Consent(Policy):
    approved_by: str = Field(min_length=1)
    broker: Literal["robinhood_mcp"]
    account: str = Field(min_length=1)
    expires_at: AwareDatetime


class Mandate(Policy):
    restricted_symbols: tuple[str, ...] = ()
    max_trades_per_day: int = Field(ge=0)
    max_total_exposure: float = Field(ge=0)
    allowed_instruments: tuple[Literal["equity"], ...]
    universe: Universe
    max_auto_order_notional: float | None = Field(default=None, gt=0)
    max_auto_daily_notional: float | None = Field(default=None, gt=0)
    max_daily_loss: float | None = Field(default=None, gt=0)
    max_drawdown: float | None = Field(default=None, gt=0, le=1)
    consent: Consent | None = None


def _day(stamp):
    return stamp.astimezone(NY).date()


def _price(value):
    return value is not None and isfinite(value) and value > 0


def _volume(store, symbol, window, now):
    # Daily bars are keyed by their exchange session date. Ignore today's
    # incomplete bar and refuse a sparse history instead of padding it.
    day = _day(now)
    dates = set()
    while len(dates) < window:
        day -= timedelta(days=1)
        if is_trading_day(day):
            dates.add(day)
    bars = store.list_price_bars(symbol, limit=window + 1, as_of=now)
    values = {}
    for bar in bars:
        session = bar.timestamp.date()
        if session not in dates:
            continue
        if session in values or not _price(bar.close) or not _price(bar.volume):
            return None
        values[session] = bar.close * bar.volume
    return sum(values.values()) / window if len(values) == window else None


def _unfilled(store, proposal):
    if (
        proposal.status in {ProposalStatus.FILLED, ProposalStatus.FAILED}
        and proposal.execution
    ):
        return 0
    receipt = proposal.execution
    snapshot = store.get_broker_order(receipt.broker_order_id) if receipt else None
    if proposal.status == ProposalStatus.CANCELLED and (
        (snapshot and snapshot.status == "cancelled")
        or (receipt and receipt.status in {"cancelled", "canceled"})
    ):
        return 0
    return _remaining(proposal.quantity, snapshot.filled_quantity if snapshot else 0)


def _remaining(quantity, filled):
    if not _price(quantity) or not isfinite(filled) or not 0 <= filled <= quantity:
        raise MandateRefusal("mandate.quantity: invalid pending quantity")
    return quantity - filled


def _pending(store, proposal):
    remaining = _unfilled(store, proposal)
    if not remaining:
        return 0
    if not _price(proposal.limit_price):
        raise MandateRefusal("mandate.max_total_exposure: unknown outstanding notional")
    return remaining * proposal.limit_price


def _opening_book(store, day):
    trades, pending = 0, 0.0
    for order in store.list_proposals(limit=None):
        if order.side != OrderSide.BUY or not (
            order.execution or order.dispatch_reserved_at
        ):
            continue
        # Legacy orders have no immutable submission time. Count conservatively.
        if _day(order.dispatch_reserved_at or order.updated_at) == day:
            trades += 1
        pending += _pending(store, order)
    return trades, pending


def _book_version(store):
    # Broker reads happen outside the lock. Reject a snapshot spanning a
    # reconciliation, concurrent reservation, cancellation or portfolio sync.
    return (
        {p.symbol: (p.quantity, p.average_price) for p in store.list_positions()},
        {
            p.id: (p.status, p.dispatch_reserved_at, p.updated_at)
            for p in store.list_proposals(limit=None)
            if p.execution or p.dispatch_reserved_at
        },
        {
            o.broker_order_id: (o.status, o.filled_quantity)
            for o in store.list_broker_orders(limit=None)
        },
    )


@dataclass(frozen=True)
class MarketSnapshot:
    version: tuple
    broker_quantity: float | None = None
    held: float = 0
    quote: float | None = None
    gross: float = 0
    external: float = 0
    account: object | None = None


def _external_amount(row, side):
    """USD reserved for a buy or shares reserved for a sell."""
    try:
        quantity = float(row["quantity"])
        filled = float(row.get("cumulative_quantity", row.get("filled_quantity", 0)))
        price = (
            float(row.get("price") or row.get("limit_price"))
            if side == OrderSide.BUY
            else 1
        )
    except (TypeError, ValueError, KeyError, OverflowError):
        raise MandateRefusal(
            "mandate.max_total_exposure: incomplete broker order"
        ) from None
    if not _price(price):
        raise MandateRefusal("mandate.max_total_exposure: unpriced broker order")
    return _remaining(quantity, filled) * price


def _local_refs(store, order):
    ids, refs = set(), set()
    for proposal in store.list_proposals(limit=None):
        if (
            proposal.side == order.side
            and proposal.execution
            and _unfilled(store, proposal)
        ):
            ids.add(proposal.execution.broker_order_id)
            refs.add(proposal.id)
        # The normal sell path cancels its own stops and checks confirmation.
        stop = proposal.protective_order
        if (
            order.side == OrderSide.SELL
            and stop
            and stop.symbol == order.symbol
            and proposal.strategy_id == order.strategy_id
        ):
            if stop.broker_order_id:
                ids.add(stop.broker_order_id)
            for link in stop.raw.get("advanced_order_links") or []:
                if isinstance(link, dict):
                    leg = link.get("order")
                    leg_id = leg.get("id") if isinstance(leg, dict) else None
                    if leg_id or link.get("order_id"):
                        ids.add(leg_id or link["order_id"])
    return ids, refs


def _external(store, orders, order):
    ids, refs = _local_refs(store, order)
    total = 0.0
    for row in orders:
        state = row.get("state") or row.get("status")
        if state in {
            "filled",
            "cancelled",
            "canceled",
            "failed",
            "rejected",
            "expired",
            "voided",
            "partially_filled_rest_cancelled",
        }:
            continue
        if row.get("side") not in {"buy", "sell"}:
            raise MandateRefusal(
                "mandate.max_total_exposure: unknown broker order side"
            )
        if (
            row["side"] != order.side
            or row.get("id") in ids
            or row.get("ref_id") in refs
        ):
            continue
        if order.side == OrderSide.SELL:
            symbol = str(row.get("symbol") or "").strip().upper()
            if not symbol:
                raise MandateRefusal("mandate.quantity: missing broker sell symbol")
            if symbol != order.symbol:
                continue
        total += _external_amount(row, order.side)
    return total


def _gross(positions, marks=None):
    gross = 0.0
    for position in positions:
        if not position.quantity:
            continue
        price = (
            position.average_price
            if marks is None
            else marks.get(position.symbol.upper())
        )
        if not _price(price) or not isfinite(position.quantity):
            raise MandateRefusal("mandate.max_total_exposure: missing position mark")
        gross += abs(position.quantity) * price
    return gross


def check_dispatch(broker, proposal=None):
    """The HTTP transport runs in asyncio.to_thread, which copies this context."""
    permit = _active.get()
    if permit is None:
        if broker.broker_name == "robinhood_mcp" or getattr(
            broker, "mandate_required", False
        ):
            raise MandateRefusal(
                "mandate.authorization: use the reviewed order workflow"
            )
        return
    guard, order, day, account = permit
    if guard.broker is not broker or (proposal is not None and order is not proposal):
        raise MandateRefusal("mandate.authorization: wrong order")
    guard.check_current(account)
    if order.strategy_id and order.side == "buy":
        from ..strategies.registry import registry

        spec = registry(guard.store).entries.get(order.strategy_id)
        if not spec or spec.mode != ("live" if guard.live else "paper"):
            raise MandateRefusal("registry mode changed")
    if order.automatic_notional is not None:
        from .automatic import recheck

        recheck(guard, order)
    if _day(utc_now()) != day:
        raise MandateRefusal("mandate.max_trades_per_day: session changed")


def simulation_policy():
    path = os.getenv("TRADING_PLATFORM_MANDATE_PATH")
    if not path:
        return None
    try:
        return Mandate.model_validate_json(Path(path).read_bytes())
    except (OSError, ValidationError):
        raise ValueError("mandate.configuration: unreadable or invalid file") from None


class MandateGuard:
    def __init__(self, store, broker):
        self.store = store
        self.broker = broker
        self.live = broker.broker_name == "robinhood_mcp"
        path = os.getenv("TRADING_PLATFORM_MANDATE_PATH")
        self.path = Path(path).absolute() if path else None
        self.policy = None
        self.enabled = self.live or self.path is not None
        broker.mandate_required = self.enabled
        if self.path:
            try:
                self.policy = self._load()
            except MandateRefusal:
                store.audit("mandate_unavailable", reason="mandate.configuration")

    def _load(self):
        try:
            return Mandate.model_validate_json(self.path.read_bytes())
        except (OSError, ValidationError):
            raise MandateRefusal(
                "mandate.configuration: unreadable or invalid file"
            ) from None

    def check_current(self, account=None):
        if self.policy is None or self._load() != self.policy:
            raise MandateRefusal(
                "mandate.configuration: missing or changed, restart after approval"
            )
        if self.live:
            consent = self.policy.consent
            if consent is None or consent.broker != self.broker.broker_name:
                raise MandateRefusal("mandate.consent: missing or wrong broker")
            if consent.expires_at <= utc_now():
                raise MandateRefusal("mandate.consent.expires_at: expired")
            if account is not None and account != consent.account:
                raise MandateRefusal("mandate.consent.account: mismatch")

    def _universe(self, order, now, quote):
        rules = self.policy.universe
        if order.symbol.upper() in {s.upper() for s in rules.excluded_symbols}:
            raise MandateRefusal("mandate.universe.excluded_symbols")
        if order.order_type != OrderType.LIMIT or not _price(order.limit_price):
            raise MandateRefusal("mandate.max_total_exposure: bounded limit required")
        if not _price(quote) or min(order.limit_price, quote) < rules.min_price:
            raise MandateRefusal("mandate.universe.min_price")
        if rules.min_average_daily_dollar_volume:
            adv = _volume(self.store, order.symbol, rules.lookback_days, now)
            if (
                adv is None
                or not isfinite(adv)
                or adv < rules.min_average_daily_dollar_volume
            ):
                raise MandateRefusal("mandate.universe.min_average_daily_dollar_volume")

    def _limits(self, order, now, market=None):
        if "equity" not in self.policy.allowed_instruments:
            raise MandateRefusal("mandate.allowed_instruments")
        if not _price(order.quantity):
            raise MandateRefusal("mandate.quantity")
        if order.symbol.strip().upper() in {
            s.strip().upper() for s in self.policy.restricted_symbols
        }:
            raise MandateRefusal("mandate.restricted_symbols")
        # Long-only exits do not consume opening capacity.
        if order.side == OrderSide.SELL:
            return {}
        quote = market.quote if market else order.limit_price
        observed = market.gross if market else 0
        self._universe(order, now, quote)
        count, pending = _opening_book(self.store, _day(now))
        if count >= self.policy.max_trades_per_day:
            raise MandateRefusal("mandate.max_trades_per_day")
        balance = market.account if market else self.store.get_account_state()
        gross = (
            observed
            if market
            else (
                max(0, balance.equity - balance.cash)
                if balance
                else _gross(self.store.list_positions())
            )
        )
        projected = (
            gross
            + pending
            + order.quantity * order.limit_price
            + (market.external if market else 0)
        )
        if not isfinite(projected) or projected > self.policy.max_total_exposure:
            raise MandateRefusal("mandate.max_total_exposure")
        if balance is not None:
            needed = (
                pending
                + order.quantity * order.limit_price
                + (market.external if market else 0)
            )
            if (
                not _price(balance.cash)
                or not _price(balance.equity)
                or needed > balance.cash
                or projected > balance.equity
            ):
                raise MandateRefusal("mandate.leverage: cash or equity exceeded")
        return {"opening_orders_today": count, "projected_gross": projected}

    def review(self, order, decision):
        if not self.enabled:
            return
        try:
            self.check_current()
            decision.checks["mandate"] = self._limits(order, utc_now())
        except MandateRefusal as exc:
            decision.approved = False
            decision.reasons.append(str(exc))

    async def _market(self, order):
        version = _book_version(self.store)
        # Read buys before positions so a fill between reads is conservative.
        orders = await self.broker.account_orders()
        external = _external(self.store, orders, order)
        positions = await self.broker.get_positions()
        if order.side == OrderSide.SELL:
            held = sum(
                p.quantity for p in positions if p.symbol.upper() == order.symbol
            )
            return MarketSnapshot(version, held=held - external, broker_quantity=held)
        symbols = {p.symbol.upper() for p in positions if p.quantity} | {order.symbol}
        quotes = await self.broker.get_equity_quotes(sorted(symbols))
        marks = {q.symbol.upper(): q.last_trade_price for q in quotes}
        return MarketSnapshot(
            version,
            quote=marks.get(order.symbol),
            broker_quantity=sum(
                p.quantity for p in positions if p.symbol.upper() == order.symbol
            ),
            gross=_gross(positions, marks),
            external=external,
            account=await self.broker.get_account(),
        )

    def _check_exit(self, order, held):
        reserved = sum(
            _unfilled(self.store, other)
            for other in self.store.list_proposals(limit=None)
            if other.side == OrderSide.SELL
            and other.symbol == order.symbol
            and (other.execution or other.dispatch_reserved_at)
        )
        if not isfinite(held) or held < order.quantity + reserved:
            raise MandateRefusal(
                "mandate.quantity: sell exceeds available broker position"
            )

    def reservation_lock(self):
        path = getattr(self.store, "path", None)
        return locked(str(path) + ".mandate") if path else _MEMORY_LOCK

    @contextmanager
    def authorize(self, order, market, account):
        # Claim capacity under a short cross-process lock. Never hold it
        # over an await. A transport timeout retains the uncertain reservation.
        with self.reservation_lock():
            self.check_current(account)
            now = utc_now()
            self._current_order(order, account)
            self._limits(order, now, market)
            if market.version != _book_version(self.store):
                raise MandateRefusal(
                    "mandate.authorization: account changed during broker reads"
                )
            if order.side == OrderSide.SELL:
                self._check_exit(order, market.held)
            from ..strategies.sleeves import guard

            self._ownership(order, market)
            guard(self, order, market.account)
            if order.execution_policy and order.execution_policy.checks.get(
                "paper_automatic"
            ):
                from .automatic import reserve

                order.automatic_notional = reserve(self, order, now)
            order.dispatch_reserved_at = now
            self.store.save_proposal(order)
        token = _active.set((self, order, _day(now), account))
        try:
            yield
        except (MandateRefusal, TradingHalted):
            if order.dispatch_reserved_at:
                order.dispatch_reserved_at = None
                order.automatic_notional = None
                self.store.save_proposal(order)
            raise
        finally:
            _active.reset(token)

    def _ownership(self, order, market):
        from math import isclose
        from ..strategies.sleeves import book

        if market.broker_quantity is not None and not isclose(
            book(self.store).total(order.symbol), market.broker_quantity, abs_tol=1e-8
        ):
            raise MandateRefusal(
                "position_mismatch: account changed, sync and review again"
            )

    def _current_order(self, order, account):
        current = self.store.get_proposal(order.id)
        if (
            not current
            or current.status != ProposalStatus.APPROVED_FOR_EXECUTION
            or current != order
            or current.execution
            or current.dispatch_reserved_at
        ):
            raise MandateRefusal("mandate.authorization: already dispatched or changed")
        if self.live and not account:
            raise MandateRefusal("mandate.consent.account: unavailable")

    async def _simulated(self, order, send):
        from ..strategies.sleeves import guard

        if not order.strategy_id and order.side == "buy":
            return await send(order)
        account = await self.broker.get_account() if order.side == "buy" else None
        with self.reservation_lock():
            current = self.store.get_proposal(order.id)
            if current != order or current.execution or current.dispatch_reserved_at:
                raise MandateRefusal("already dispatched or changed")
            guard(self, order, account)
            order.dispatch_reserved_at = utc_now()
            self.store.save_proposal(order)
        try:
            return await send(order)
        except (MandateRefusal, TradingHalted):
            order.dispatch_reserved_at = None
            self.store.save_proposal(order)
            raise

    async def dispatch(self, order, send):
        if not self.enabled:
            return await self._simulated(order, send)
        try:
            self.check_current()
            account = await self.broker.account_number() if self.live else None
            if self.live and not account:
                raise MandateRefusal("mandate.consent.account: unavailable")
            self.check_current(account)
            market = await self._market(order)
            with self.authorize(order, market, account):
                return await send(order)
        except MandateRefusal as exc:
            self.store.audit("mandate_refused", proposal_id=order.id, reason=str(exc))
            raise
