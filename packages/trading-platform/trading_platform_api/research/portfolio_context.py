# Adapted from TradingAgents tradingagents/portfolio.py (Apache-2.0, upstream 8b22d43).
# Modified for quant-agent-trading-platform: built from the broker-synced account
# and positions in the store instead of a JSON file. See third_party/README.md.
"""The book as the decision agents see it.

Three states stay distinct: a position, a flat book, and no context at all.
Treating "never synced" as "flat" would invent a fact about the account.
"""

from __future__ import annotations

from ..store import Repository


def render_portfolio_context(store: Repository, symbol: str, currency: str = "USD") -> str:
    """The portfolio block for ``symbol``, or "" when the account was never synced."""
    account = store.get_account_state()
    positions = [p for p in store.list_positions() if p.quantity]
    if account is None and not positions:
        return ""

    symbol = symbol.strip().upper()
    held = next((p for p in positions if p.symbol.upper() == symbol), None)
    if held is None:
        lines = [f"- No current position in {symbol}"]
    else:
        lines = [f"- Current position in {symbol}: {held.quantity:,.4g} shares, "
                 f"average price {held.average_price:,.2f} {currency}"]
    if account is not None:
        lines.append(f"- Cash available: {account.cash:,.2f} {currency}; buying power "
                     f"{account.buying_power:,.2f}; account equity {account.equity:,.2f}")
        lines.append(f"- Account snapshot as of {account.updated_at:%Y-%m-%d %H:%M} UTC")
    others = [p for p in positions if p is not held]
    if others:
        lines.append("- Other positions: " + ", ".join(f"{p.symbol.upper()} {p.quantity:,.4g}" for p in others))
    lines.append("- Orders are long-only equities; position size is set by the platform's risk limits.")
    return "Portfolio at the analysis date:\n" + "\n".join(lines)
