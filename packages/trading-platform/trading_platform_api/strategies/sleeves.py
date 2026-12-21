"""Account ownership in fill units. Never infer strategy ownership from broker totals."""

from math import isfinite, isclose
from threading import RLock
from pydantic import BaseModel, Field
from ..data.files import locked
from .registry import registry, check_total, COMBINED, RANKED
from ..trading.mandate import _unfilled, MandateRefusal

MANUAL = "manual"
_MUTEX = RLock()


class SleevePosition(BaseModel):
    strategy_id: str
    symbol: str
    quantity: float = 0
    average_price: float = 0


class SleeveBook(BaseModel):
    positions: dict[str, dict[str, SleevePosition]] = Field(default_factory=dict)
    exits: set[str] = Field(default_factory=set)
    version: int = 0

    def position(self, sid, symbol):
        owner = sid or MANUAL
        return self.positions.setdefault(symbol, {}).setdefault(
            owner, SleevePosition(strategy_id=owner, symbol=symbol)
        )

    def total(self, s):
        return sum(p.quantity for p in self.positions.get(s, {}).values())

    def rows(self):
        return [
            p for group in self.positions.values() for p in group.values() if p.quantity
        ]


def lock(store):
    path = getattr(store, "path", None)
    return locked(str(path) + ".sleeves") if path else _MUTEX


def book(store):
    current = store.sleeve_book()
    if current:
        return current.model_copy(deep=True)
    result = SleeveBook()
    for p in store.list_positions():
        row = result.position(MANUAL, p.symbol)
        row.quantity, row.average_price = p.quantity, p.average_price
    return result


def baseline(store):
    if store.sleeve_book() is None:
        store.save_sleeves(book(store))


def remaining(held, qty):
    return held - qty if held - qty > 1e-12 else 0.0


def apply(store, proposal, qty, price):
    ledger = book(store)
    row = ledger.position(proposal.strategy_id, proposal.symbol)
    if proposal.side == "buy":
        row.average_price = (row.quantity * row.average_price + qty * price) / (
            row.quantity + qty
        )
        row.quantity += qty
    else:
        if row.quantity + 1e-8 < qty:
            raise ValueError("position_mismatch: fill exceeds sleeve")
        row.quantity = remaining(row.quantity, qty)
    ledger.version += 1
    return ledger


def protective_fill(store, proposal, order):
    with lock(store):
        ledger = book(store)
        key = order.broker_order_id or proposal.id
        if key in ledger.exits:
            return
        row = ledger.position(proposal.strategy_id, proposal.symbol)
        qty = float(order.raw.get("filled_quantity") or order.quantity)
        if not isfinite(qty) or qty <= 0 or qty > row.quantity + 1e-8:
            store.audit("sleeve_exit_mismatch", proposal_id=proposal.id)
            return
        row.quantity = remaining(row.quantity, qty)
        ledger.exits.add(key)
        ledger.version += 1
        store.save_sleeves(ledger)


def _check_stops(store, symbol, ledger, allocation=None):
    from ..trading.protective_orders import ProtectiveOrderService

    reserved = {}
    for p in store.list_proposals(limit=None):
        stop = p.protective_order
        if stop and stop.symbol == symbol and ProtectiveOrderService._is_open(stop):
            sid = p.strategy_id or MANUAL
            reserved[sid] = reserved.get(sid, 0) + stop.quantity
    for sid, qty in reserved.items():
        held = ledger.position(sid, symbol).quantity
        if held + 1e-8 < qty or (
            allocation is not None and allocation.get(sid, 0) != held
        ):
            raise MandateRefusal("reconcile active protective orders first")


def _transfer_basis(before, allocation, account, acquisition_price):
    donated = [
        (max(0, p.quantity - allocation.get(sid, 0)), p.average_price)
        for sid, p in before.items()
    ]
    total = sum(q for q, _ in donated)
    cost = sum(q * price for q, price in donated)
    if account:
        extra = max(0, account.quantity - sum(p.quantity for p in before.values()))
        if extra > 1e-8:
            # Aggregate broker basis need not track the individual lots sold.
            price = (
                acquisition_price
                if extra < account.quantity - 1e-8
                else account.average_price
            )
            if not price or not isfinite(price) or price <= 0:
                raise ValueError(
                    "provide the verified acquisition_price for additional shares"
                )
            cost += extra * price
            total += extra
    return cost / total if total else 0


def assign(store, symbol, allocation, version, actor, *, acquisition_price=None):  # noqa: PLR0913
    with lock(store):
        ledger = book(store)
        account = store.get_position(symbol)
        actual = account.quantity if account else 0
        if ledger.version != version or not isclose(
            sum(allocation.values()), actual, abs_tol=1e-8
        ):
            raise ValueError("stale assignment or quantities do not match broker")
        before = ledger.positions.get(symbol, {})
        if any(
            p.symbol == symbol
            and (p.execution or p.dispatch_reserved_at)
            and _unfilled(store, p)
            for p in store.list_proposals(limit=None)
        ):
            raise ValueError("unsettled orders prevent reassignment")
        _check_stops(store, symbol, ledger, allocation)
        basis = _transfer_basis(before, allocation, account, acquisition_price)
        ledger.positions[symbol] = {}
        for sid, qty in allocation.items():
            if (
                sid not in {*registry(store).entries, MANUAL}
                or not isfinite(qty)
                or qty < 0
            ):
                raise ValueError("invalid sleeve assignment")
            row = ledger.position(sid, symbol)
            row.quantity = qty
            kept = min(before[sid].quantity, qty) if sid in before else 0
            cost = before[sid].average_price * kept if kept else 0
            row.average_price = (cost + (qty - kept) * basis) / qty if qty else 0
        ledger.version += 1
        store.save_sleeves(ledger)
        store.audit(
            "sleeves_assigned",
            actor=actor,
            symbol=symbol,
            allocation=allocation,
            acquisition_price=acquisition_price,
            version=ledger.version,
        )
        return ledger.version


def _pending(store, order):
    for p in store.list_proposals(limit=None):
        if p.id != order.id and (p.execution or p.dispatch_reserved_at):
            qty = _unfilled(store, p)
            if qty:
                yield p, qty


def _buys(store, order, state, ledger, account):  # noqa: PLR0913
    spec = state.entries[order.strategy_id]
    budget = spec.budget
    equity = account.equity if account else 0
    if not isfinite(equity) or equity < 0:
        raise ValueError("invalid account equity")
    check_total(state.entries, equity)
    amount = order.quantity * (order.limit_price or 0)
    if not isfinite(amount) or not 0 < amount <= budget.max_order_notional:
        raise ValueError("sleeve order cap")
    held = {
        p.symbol: p.quantity * p.average_price
        for p in ledger.rows()
        if p.strategy_id == order.strategy_id
    }
    for p, qty in _pending(store, order):
        if p.side == "buy" and p.strategy_id == order.strategy_id:
            held[p.symbol] = held.get(p.symbol, 0) + qty * (
                p.limit_price or float("inf")
            )
    held[order.symbol] = held.get(order.symbol, 0) + amount
    if (
        len(held) > budget.max_positions
        or held[order.symbol] > budget.max_symbol_notional
    ):
        raise ValueError("sleeve position cap")
    if sum(held.values()) > budget.capital(equity):
        raise ValueError("sleeve capital cap")


def guard(mandate, order, account=None):
    store = mandate.store
    ledger = book(store)
    state = registry(store, mandate.broker.broker_name)
    pos = store.get_position(order.symbol)
    if not isclose(
        ledger.total(order.symbol), pos.quantity if pos else 0, abs_tol=1e-8
    ):
        raise MandateRefusal(
            "position_mismatch: sleeve sum differs from account, sync and review the sell again"
        )
    if order.side == "sell":
        _check_stops(store, order.symbol, ledger)
        available = ledger.position(order.strategy_id, order.symbol).quantity
        reserved = sum(
            q
            for p, q in _pending(store, order)
            if p.side == "sell"
            and p.symbol == order.symbol
            and p.strategy_id == order.strategy_id
        )
        if available + 1e-8 < order.quantity + reserved:
            raise MandateRefusal("sell exceeds available sleeve quantity")
        return
    if not order.strategy_id:
        return
    spec = state.entries.get(order.strategy_id)
    expected = "live" if mandate.live else "paper"
    if order.strategy_id == COMBINED and any(
        state.entries[k].mode == "off" for k in (RANKED, spec.reviewer)
    ):
        raise MandateRefusal("combined strategy is suspended")
    if not spec or spec.mode != expected:
        raise MandateRefusal("registry mode does not permit opening orders")
    if order.strategy_id in (RANKED, COMBINED) and (
        not spec.backtest_id or not mandate.enabled
    ):
        raise MandateRefusal("ranked dispatch requires registry approval and mandate")
    try:
        _buys(store, order, state, ledger, account or store.get_account_state())
    except ValueError as exc:
        raise MandateRefusal(str(exc)) from exc
