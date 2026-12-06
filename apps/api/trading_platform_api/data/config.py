"""Settings shared by the research data vendors, read from the environment.

``TRADING_PLATFORM_DATA_CACHE_DIR``   where vendors cache raw responses
                                      (default: apps/data/cache)
``TRADING_PLATFORM_<KIND>_VENDORS``   comma-separated vendor order per data kind,
                                      e.g. STATEMENT_VENDORS=sec_edgar,yfinance
"""

from __future__ import annotations

import os
from pathlib import Path

DEFAULT_CACHE_DIR = Path(__file__).resolve().parents[3] / "data" / "cache"  # apps/data, beside the database

# Vendor order per data kind, first that serves wins. Point-in-time sources come
# first so a historical run sees what was known then.
DEFAULT_VENDORS = {
    "ohlcv": ("yfinance", "alpha_vantage", "robinhood"),
    "statement": ("sec_edgar", "yfinance", "alpha_vantage"),
    "fundamentals": ("yfinance", "alpha_vantage", "robinhood"),
    "news": ("yfinance", "alpha_vantage"),
    "global_news": ("yfinance", "alpha_vantage"),
    "insider": ("yfinance", "alpha_vantage"),
}


def cache_dir() -> Path:
    return Path(os.getenv("TRADING_PLATFORM_DATA_CACHE_DIR") or DEFAULT_CACHE_DIR)


def vendor_order(kind: str) -> tuple[str, ...]:
    raw = os.getenv(f"TRADING_PLATFORM_{kind.upper()}_VENDORS", "")
    configured = tuple(v.strip().lower() for v in raw.split(",") if v.strip())
    return configured or DEFAULT_VENDORS[kind]


def package_version() -> str:
    return "0.1.0"
