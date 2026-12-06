# Adapted from TradingAgents tradingagents/dataflows/symbols.py (Apache-2.0, upstream 8b22d43).
# Modified for quant-agent-trading-platform: US equities only. See third_party/README.md.
"""Symbol normalization for vendor calls, and ticker values safe to use in a path.

The broker boundary trades US equities, so the forex, crypto and HK rules of the
upstream module are dropped. Index aliases stay because benchmarks (``SPY``,
``^GSPC``) are read through the same vendors.
"""

from __future__ import annotations

import re

_ALIASES = {
    "SPX500": "^GSPC", "US500": "^GSPC", "SPX": "^GSPC",
    "NAS100": "^NDX", "US100": "^NDX",
    "US30": "^DJI",
}

# Letters, digits, and the punctuation real tickers use (BRK.B, BF-B, ^GSPC, GC=F).
_SAFE = re.compile(r"^[A-Z0-9^][A-Z0-9.\-=^]{0,14}$")


def normalize_symbol(raw: str) -> str:
    """Map a user/broker symbol to the canonical vendor symbol (upper-cased)."""
    if not isinstance(raw, str):
        raise ValueError("symbol must be a string")
    symbol = raw.strip().upper().rstrip("+")
    if not symbol:
        raise ValueError("symbol is required")
    return _ALIASES.get(symbol, symbol)


def safe_ticker_component(symbol: str) -> str:
    """Return ``symbol`` if it is safe to use in a file name or cache key, else raise."""
    if not _SAFE.match(symbol or "") or ".." in symbol:
        raise ValueError(f"unsafe ticker symbol: {symbol!r}")
    return symbol
