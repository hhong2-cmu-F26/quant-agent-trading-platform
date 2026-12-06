# Adapted from TradingAgents tradingagents/dataflows/vendors/alpha_vantage/__init__.py (Apache-2.0, upstream 8b22d43).
# Modified for quant-agent-trading-platform. See third_party/README.md.
"""Alpha Vantage, a keyed fallback vendor (``ALPHA_VANTAGE_API_KEY``).

Indicators are not ported: this platform computes them locally from stored bars
whichever vendor supplied the bars.
"""
from .fundamentals import get_balance_sheet, get_cashflow, get_fundamentals, get_income_statement
from .news import get_global_news, get_insider_transactions, get_news
from .ohlcv import AlphaVantageOHLCVVendor
from .stock import get_stock

__all__ = [
    "AlphaVantageOHLCVVendor",
    "get_balance_sheet",
    "get_cashflow",
    "get_fundamentals",
    "get_global_news",
    "get_income_statement",
    "get_insider_transactions",
    "get_news",
    "get_stock",
]
