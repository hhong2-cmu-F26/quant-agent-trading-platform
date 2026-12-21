"""Paper broker. Ordinary orders use the shared daily fill and cost model."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..strategies.fills import Costs, fill, split
from .capabilities import SIMULATED
from .gateway import BrokerGateway, ExitBracket, ProtectiveOrderUpdate
from ..data.date_window import market_today
from ..data.files import locked
from ..core.models import (
    AccountState,
    BrokerOrderSnapshot,
    BrokerOrderStatus,
    BrokerReview,
    EquityQuote,
    EquityTradability,
    ExecutionReceipt,
    OrderProposal,
    OrderSide,
    OrderType,
    PortfolioPosition,
    ProtectiveOrderStatus,
    TradabilityState,
)
from ..core.store import Repository

_LOCK = threading.Lock()
OPEN = {BrokerOrderStatus.SUBMITTED.value, BrokerOrderStatus.PARTIALLY_FILLED.value}


class PaperGateway(BrokerGateway):
    # An unfilled order expires after this many bars.
    EXPIRE_AFTER_DAYS = 1
    # The simulated bid/ask spread around the last close.
    SPREAD_BPS = 5.0

    capabilities = SIMULATED
    broker_name = "paper"

    def __init__(  # noqa: PLR0913 - retain positional compatibility for existing broker factories
        self,
        store: Repository,
        state_path: str | Path,
        starting_cash: float = 100_000.0,
        today=market_today,
        *,
        costs: Costs | None = None,
    ):
        from .halt import HaltGuard

        self.halt_guard = HaltGuard(store, self.broker_name)
        self.store = store
        self.state_path = Path(state_path)
        self.starting_cash = float(starting_cash)
        self.expire_after_days = self.EXPIRE_AFTER_DAYS
        self.spread_bps = self.SPREAD_BPS
        self._today = today
        self.costs = costs or Costs()

    # -- state ----------------------------------------------------------------

    @contextmanager
    def _book(self) -> Iterator[None]:
        """Hold the book for one read-change-write: across threads, and across the API
        and worker processes that share the file."""
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        with _LOCK, locked(self.state_path):
            yield

    def _bar_stored(self, symbol: str, day: str) -> bool:
        """Whether ``day``'s bar is already stored, so the session has traded."""
        return any(
            b.timestamp.strftime("%Y-%m-%d") == day
            for b in self.store.list_price_bars(symbol, limit=5)
        )

    def _load(self) -> dict[str, Any]:
        if self.state_path.exists():
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        return {"cash": self.starting_cash, "positions": {}, "orders": {}}

    def _save(self, state: dict[str, Any]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(self.state_path)

    def _settled(self) -> dict[str, Any]:
        """Load the book and fill or expire every open order the stored bars now decide."""
        with self._book():
            state = self._load()
            changed = self._splits(state)
            for order in state["orders"].values():
                if order["status"] in OPEN:
                    changed |= self._try_fill(state, order)
            for oco in state.setdefault("protective", {}).values():
                if oco["status"] == ProtectiveOrderStatus.ACTIVE.value:
                    changed |= self._try_exit(state, oco)
            changed |= self._splits(state)
            if changed:
                self._save(state)
            return state

    def _splits(self, state):
        changed = False
        for symbol, pos in state["positions"].items():
            since = pos.get("as_of")
            if not since:
                continue
            for bar in self._bars_from(symbol, since, after=True):
                day = bar.timestamp.date().isoformat()
                ratio = split(bar)
                if ratio == 1:
                    continue
                pos["quantity"] *= ratio
                pos["average_price"] /= ratio
                pos["as_of"] = day
                for oco in state.get("protective", {}).values():
                    if (
                        oco["symbol"] == symbol
                        and oco["status"] == "active"
                        and oco["placed_date"] < day
                    ):
                        oco["quantity"] *= ratio
                        for k in ("stop_loss_price", "take_profit_price"):
                            oco[k] /= ratio
                changed = True
        return changed

    def _bars_from(self, symbol: str, day: str, after: bool = False):
        return [
            b
            for b in self.store.list_price_bars(symbol, limit=400)
            if (
                b.timestamp.strftime("%Y-%m-%d") > day
                if after
                else b.timestamp.strftime("%Y-%m-%d") >= day
            )
        ]

    def _try_fill(self, state: dict[str, Any], order: dict[str, Any]) -> bool:
        # An order placed after its day's bar was stored can't trade on that bar: the
        # session it describes is over.
        bars = self._bars_from(
            order["symbol"],
            order["placed_date"],
            after=bool(order.get("placed_after_bar")),
        )
        for index, bar in enumerate(bars):
            if index >= self.expire_after_days:
                order["status"] = BrokerOrderStatus.CANCELLED.value
                order["note"] = (
                    f"expired unfilled after {self.expire_after_days} bar(s)"
                )
                return True
            day = bar.timestamp.date().isoformat()
            key = order["symbol"] + ":" + day
            used = state.setdefault("participation", {}).get(key, 0)
            limit = (
                order.get("limit_price") if order["order_type"] != "market" else None
            )
            result = fill(
                bar, (order["side"], order["quantity"], limit), self.costs, used
            )
            if result is None:
                continue
            if (
                order["side"] == "buy"
                and result.quantity * result.price + result.fee > state["cash"]
            ):
                order.update(status="cancelled", note="cash-only fill declined")
                return True
            order["fill_size"] = result.quantity
            self._apply_fill(state, order, result.price, day)
            qty = order["filled_quantity"]
            state["participation"][key] = used + qty
            order["cost"] = result.cost * qty / result.quantity
            order["fee"] = result.fee * qty / result.quantity
            state["cash"] -= order["fee"]
            if qty < order["quantity"]:
                order.update(status="cancelled", note="day order remainder cancelled")
            return True
        return False

    def _try_exit(self, state: dict[str, Any], oco: dict[str, Any]) -> bool:
        """An OCO exit triggers on a bar after the day it was placed; the stop wins a bar that
        reaches both legs (the conservative reading of a daily bar)."""
        for bar in self._bars_from(oco["symbol"], oco["placed_date"]):
            day = bar.timestamp.strftime("%Y-%m-%d")
            if day <= oco["placed_date"]:
                continue
            if bar.volume <= 0:
                continue
            if bar.low <= oco["stop_loss_price"]:
                status, price = (
                    ProtectiveOrderStatus.STOP_LOSS_FILLED,
                    min(bar.open, oco["stop_loss_price"]),
                )
            elif bar.high >= oco["take_profit_price"]:
                status, price = (
                    ProtectiveOrderStatus.TAKE_PROFIT_FILLED,
                    max(bar.open, oco["take_profit_price"]),
                )
            else:
                continue
            held = state["positions"].get(oco["symbol"], {}).get("quantity", 0.0)
            quantity = min(oco["quantity"], held)
            if quantity > 0:
                self._apply_fill(
                    state,
                    {
                        "symbol": oco["symbol"],
                        "side": OrderSide.SELL.value,
                        "quantity": quantity,
                    },
                    price,
                    day,
                )
            oco.update(
                status=status.value,
                fill_price=price,
                filled_date=day,
                filled_quantity=quantity,
            )
            return True
        return False

    @staticmethod
    def _apply_fill(
        state: dict[str, Any],
        order: dict[str, Any],
        price: float,
        day: str,
    ) -> None:
        qty = order.get("fill_size", order["quantity"])
        position = state["positions"].setdefault(
            order["symbol"], {"quantity": 0.0, "average_price": 0.0}
        )
        if order["side"] == OrderSide.BUY.value:
            cost = position["quantity"] * position["average_price"] + qty * price
            position["quantity"] += qty
            position["average_price"] = cost / position["quantity"]
            position["as_of"] = day
            state["cash"] -= qty * price
        else:
            # A long-only book: a sell never fills past the shares held, so two sells
            # reviewed before either filled can't create cash from a short.
            qty = min(qty, position["quantity"])
            if qty <= 1e-9:
                if not position["quantity"]:
                    del state["positions"][order["symbol"]]
                order.update(
                    status=BrokerOrderStatus.CANCELLED.value,
                    filled_quantity=0.0,
                    note="no shares held when the sell would have filled",
                )
                return
            position["quantity"] -= qty
            state["cash"] += qty * price
            if position["quantity"] <= 1e-9:
                del state["positions"][order["symbol"]]
        order.update(
            status=BrokerOrderStatus.FILLED.value,
            filled_quantity=qty,
            average_fill_price=price,
            filled_date=day,
        )

    def _last_close(self, symbol: str) -> float | None:
        bars = self.store.list_price_bars(symbol, limit=1)
        return bars[-1].close if bars else None

    def _reserve(self, notional):
        rate = (
            self.costs.bps / 10000
            if self.costs.model == "bps"
            else self.costs.price_impact * self.costs.participation**2
        )
        return notional * (1 + rate)

    def _reserved_cash(self, state: dict[str, Any]) -> float:
        return sum(
            self._reserve(
                o["quantity"]
                * (o.get("limit_price") or self._last_close(o["symbol"]) or 0)
            )
            for o in state["orders"].values()
            if o["status"] in OPEN and o["side"] == OrderSide.BUY.value
        )

    # -- BrokerGateway ----------------------------------------------------------

    async def get_account(self) -> AccountState:
        state = self._settled()
        holdings = sum(
            p["quantity"] * (self._last_close(s) or p["average_price"])
            for s, p in state["positions"].items()
        )
        return AccountState(
            cash=state["cash"],
            equity=state["cash"] + holdings,
            buying_power=state["cash"] - self._reserved_cash(state),
        )

    async def get_positions(self) -> list[PortfolioPosition]:
        state = self._settled()
        return [
            PortfolioPosition(
                symbol=s, quantity=p["quantity"], average_price=p["average_price"]
            )
            for s, p in sorted(state["positions"].items())
        ]

    async def get_equity_quotes(self, symbols: list[str]) -> list[EquityQuote]:
        quotes = []
        for symbol in _normalize(symbols):
            bars = self.store.list_price_bars(symbol, limit=2)
            if not bars:
                continue
            last, half = bars[-1].close, bars[-1].close * self.spread_bps / 20_000
            quotes.append(
                EquityQuote(
                    symbol=symbol,
                    bid_price=round(last - half, 4),
                    ask_price=round(last + half, 4),
                    last_trade_price=last,
                    previous_close=bars[-2].close if len(bars) > 1 else None,
                    updated_at=bars[-1].timestamp,
                    raw={
                        "adapter": "paper",
                        "bar_date": bars[-1].timestamp.date().isoformat(),
                    },
                )
            )
        return quotes

    async def get_equity_tradability(
        self, symbols: list[str]
    ) -> list[EquityTradability]:
        return [
            EquityTradability(
                symbol=s,
                state=TradabilityState.TRADABLE
                if self._last_close(s) is not None
                else TradabilityState.UNKNOWN,
                reason=None
                if self._last_close(s) is not None
                else "no stored bars to fill against",
                raw={"adapter": "paper"},
            )
            for s in _normalize(symbols)
        ]

    async def review_equity_order(self, proposal: OrderProposal) -> BrokerReview:
        state = self._settled()
        price = proposal.limit_price or self._last_close(proposal.symbol)
        warnings: list[str] = []
        if price is None:
            return BrokerReview(
                approved=False,
                warnings=["no stored bars to price or fill this order"],
                raw={"adapter": "paper"},
            )
        notional = price * proposal.quantity
        approved = True
        if proposal.side == OrderSide.BUY:
            available = state["cash"] - self._reserved_cash(state)
            if self._reserve(notional) > available:
                approved = False
                warnings.append(
                    f"insufficient paper buying power: need {notional:.2f}, have {available:.2f}"
                )
        else:
            held = (
                state["positions"].get(proposal.symbol.upper(), {}).get("quantity", 0.0)
            )
            pending = sum(
                o["quantity"]
                for o in state["orders"].values()
                if o["status"] in OPEN
                and o["side"] == OrderSide.SELL.value
                and o["symbol"] == proposal.symbol.upper()
            )
            if proposal.quantity > held - pending:
                approved = False
                warnings.append(
                    f"paper account holds {held - pending:g} sellable shares"
                )
        return BrokerReview(
            approved=approved,
            warnings=warnings,
            estimated_notional=notional,
            raw={"adapter": "paper"},
        )

    async def _place_equity_order(self, proposal: OrderProposal) -> ExecutionReceipt:
        broker_order_id = f"paper_{proposal.id}"
        today = self._today()
        with self._book():
            self.check_halt()
            state = self._load()
            if broker_order_id not in state["orders"]:
                state["orders"][broker_order_id] = {
                    "proposal_id": proposal.id,
                    "symbol": proposal.symbol.upper(),
                    "side": proposal.side.value,
                    "quantity": proposal.quantity,
                    "order_type": proposal.order_type.value,
                    "limit_price": proposal.limit_price,
                    "placed_date": today,
                    "placed_after_bar": self._bar_stored(
                        proposal.symbol.upper(), today
                    ),
                    "placed_at": datetime.now(UTC).isoformat(),
                    "status": BrokerOrderStatus.SUBMITTED.value,
                    "filled_quantity": 0.0,
                    "average_fill_price": None,
                }
                self._save(state)
        return ExecutionReceipt(
            broker_order_id=broker_order_id,
            status="submitted",
            raw={"adapter": "paper"},
        )

    async def cancel_equity_order(self, broker_order_id: str) -> ExecutionReceipt:
        self._settled()  # a fill the bars already decided wins over the cancel
        with self._book():
            state = self._load()
            order = state["orders"].get(broker_order_id)
            if order is None:
                raise ValueError(f"unknown paper order: {broker_order_id}")
            if order["status"] in OPEN:
                order["status"] = BrokerOrderStatus.CANCELLED.value
                self._save(state)
            return ExecutionReceipt(
                broker_order_id=broker_order_id,
                status=order["status"],
                raw={"adapter": "paper"},
            )

    async def get_equity_order(self, proposal: OrderProposal) -> BrokerOrderSnapshot:
        if not proposal.execution:
            raise ValueError("proposal has no broker order")
        order = self._settled()["orders"].get(proposal.execution.broker_order_id)
        if order is None:
            raise ValueError(
                f"unknown paper order: {proposal.execution.broker_order_id}"
            )
        return BrokerOrderSnapshot(
            broker_order_id=proposal.execution.broker_order_id,
            proposal_id=proposal.id,
            symbol=order["symbol"],
            side=proposal.side,
            status=BrokerOrderStatus(order["status"]),
            submitted_quantity=order["quantity"],
            filled_quantity=order["filled_quantity"],
            average_fill_price=order["average_fill_price"],
            raw={"adapter": "paper", **order},
        )

    # -- protective (OCO) exits ---------------------------------------------------

    supports_protective_orders = True

    async def review_protective_order(self, bracket: ExitBracket) -> BrokerReview:
        symbol, quantity = bracket.symbol, bracket.quantity
        state = self._settled()
        held = state["positions"].get(symbol.upper(), {}).get("quantity", 0.0)
        committed = sum(
            o["quantity"]
            for o in state.get("protective", {}).values()
            if o["symbol"] == symbol.upper()
            and o["status"] == ProtectiveOrderStatus.ACTIVE.value
        )
        if quantity > held - committed + 1e-9:
            return BrokerReview(
                approved=False,
                warnings=[
                    f"paper account holds {held - committed:g} unprotected "
                    f"shares of {symbol.upper()}"
                ],
                raw={"adapter": "paper"},
            )
        return BrokerReview(approved=True, raw={"adapter": "paper"})

    async def place_protective_order(
        self, bracket: ExitBracket, ref_id: str
    ) -> ExecutionReceipt:
        broker_order_id = f"paper_oco_{ref_id}"
        with self._book():
            state = self._load()
            book = state.setdefault("protective", {})
            if broker_order_id not in book:
                book[broker_order_id] = {
                    "symbol": bracket.symbol.upper(),
                    "quantity": bracket.quantity,
                    "take_profit_price": bracket.take_profit_price,
                    "stop_loss_price": bracket.stop_loss_price,
                    "placed_date": self._today(),
                    "status": ProtectiveOrderStatus.ACTIVE.value,
                    "fill_price": None,
                }
                self._save(state)
        return ExecutionReceipt(
            broker_order_id=broker_order_id, status="active", raw={"adapter": "paper"}
        )

    async def cancel_protective_order(self, broker_order_id: str) -> ExecutionReceipt:
        self._settled()  # an exit the bars already triggered wins over the cancel
        with self._book():
            state = self._load()
            oco = state.get("protective", {}).get(broker_order_id)
            if oco is None:
                raise ValueError(f"unknown paper protective order: {broker_order_id}")
            if oco["status"] == ProtectiveOrderStatus.ACTIVE.value:
                oco["status"] = ProtectiveOrderStatus.CANCELLED.value
                self._save(state)
            return ExecutionReceipt(
                broker_order_id=broker_order_id,
                status=oco["status"],
                raw={"adapter": "paper"},
            )

    async def get_protective_order(self, broker_order_id: str) -> ProtectiveOrderUpdate:
        oco = self._settled().get("protective", {}).get(broker_order_id)
        if oco is None:
            raise ValueError(f"unknown paper protective order: {broker_order_id}")
        return ProtectiveOrderUpdate(
            ProtectiveOrderStatus(oco["status"]),
            fill_price=oco.get("fill_price"),
            raw={"adapter": "paper", **oco},
        )

    async def account_orders(self):
        return [
            {"id": oid, **order} for oid, order in self._settled()["orders"].items()
        ]

    async def list_agent_orders(self, since) -> list[dict[str, Any]] | None:
        stamp = since.astimezone(UTC).isoformat()
        return [
            {
                "id": oid,
                "symbol": o["symbol"],
                "side": o["side"],
                "quantity": str(o["quantity"]),
                "state": o["status"],
                "created_at": o.get("placed_at"),
            }
            for oid, o in self._settled()["orders"].items()
            if (o.get("placed_at") or "") >= stamp
        ]


def _normalize(symbols: list[str]) -> list[str]:
    return [s.strip().upper() for s in symbols if s and s.strip()]
