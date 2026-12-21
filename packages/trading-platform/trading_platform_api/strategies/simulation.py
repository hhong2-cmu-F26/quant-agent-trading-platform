"""Long-only daily book. End-of-window values are marks, never fabricated exits."""

from math import isfinite
from .fills import split, fill
from .paper import PaperMetrics, PaperPortfolio, PaperTrade, PaperTradingEngine
from ..trading.risk import RiskLimits


class Book:
    def __init__(self, cash, costs, policy=None):
        if not isfinite(cash) or cash <= 0:
            raise ValueError("starting cash must be positive")
        self.portfolio = PaperPortfolio(
            starting_cash=cash, cash=cash, equity_curve=[cash]
        )
        self.costs = costs
        self.policy = policy
        self.engine = PaperTradingEngine()
        self.trades = []
        self.marks = {}
        self.cost = self.turnover = self.closed = 0
        self.missing = set()
        self.opens = 0

    @property
    def equity(self):
        return self.portfolio.equity_curve[-1]

    def start(self, today):
        self.opens = 0
        for s, pos in self.portfolio.positions.items():
            if s not in today:
                self.missing.add(s)
                continue
            ratio = split(today[s])
            pos.quantity *= ratio
            pos.average_price /= ratio
            self.marks[s] /= ratio

    def _allowed(self, s, amount):
        limits = RiskLimits()
        p = self.policy
        gross = sum(
            pos.quantity * self.marks[symbol]
            for symbol, pos in self.portfolio.positions.items()
        )
        current = self.portfolio.positions.get(s)
        held = current.quantity * self.marks[s] if current else 0
        return (
            amount <= self.portfolio.cash
            and amount <= limits.max_order_notional
            and held + amount
            <= min(
                limits.max_symbol_position_notional,
                self.equity * limits.max_symbol_equity_pct / 100,
            )
            and (
                not p
                or (
                    "equity" in p.allowed_instruments
                    and self.opens < p.max_trades_per_day
                    and gross + amount <= p.max_total_exposure
                    and s not in {x.upper() for x in p.universe.excluded_symbols}
                )
            )
        )

    def execute(self, bar, delta, limit=None):
        s = bar.symbol.upper()
        if self.policy and s in {x.upper() for x in self.policy.restricted_symbols}:
            self.portfolio.rejected_trades.append("restricted:" + s)
            return
        side = "buy" if delta > 0 else "sell"
        f = fill(bar, (side, abs(delta), limit), self.costs)
        if not f:
            return
        amount = f.price * f.quantity
        if (delta > 0 and not self._allowed(s, amount + f.fee)) or (
            delta < 0 and amount > RiskLimits().max_order_notional
        ):
            self.portfolio.rejected_trades.append("capacity:" + s)
            return
        trade = PaperTrade(
            symbol=s,
            quantity=f.quantity,
            price=f.price,
            side=side,
            fee=f.fee,
            timestamp=bar.timestamp,
        )
        self.engine._apply_trade(self.portfolio, trade)
        self.opens += int(delta > 0)
        self.closed += int(delta < 0 and s not in self.portfolio.positions)
        self.cost += f.cost
        self.turnover += amount
        self.trades.append(trade)
        self.marks[s] = f.price

    def close(self, today):
        for s in self.portfolio.positions:
            if s in today:
                self.marks[s] = today[s].close
        self.portfolio.equity_curve.append(
            self.engine._equity(self.portfolio, self.marks)
        )

    def metrics(self):
        p = self.portfolio
        ret = 100 * (self.equity / p.starting_cash - 1)
        dd = self.engine._max_drawdown(p.equity_curve)
        return PaperMetrics(
            starting_cash=p.starting_cash,
            ending_equity=self.equity,
            return_pct=ret,
            max_drawdown_pct=dd,
            trade_count=len(self.trades),
            rejected_trade_count=len(p.rejected_trades),
            risk_adjusted_score=ret - dd,
            total_cost=self.cost,
            turnover=self.turnover / p.starting_cash,
            dividends_included=False,
        )

    def returns(self):
        curve = self.portfolio.equity_curve
        return [b / a - 1 for a, b in zip(curve, curve[1:])]
