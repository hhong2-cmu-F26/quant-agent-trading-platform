# Adapted from TradingAgents tradingagents/dataflows/router.py (Apache-2.0, upstream 8b22d43).
# Modified for quant-agent-trading-platform: a typed OHLCV vendor chain. See third_party/README.md.
"""Route a data request through an ordered vendor chain, reacting to errors by type."""

from __future__ import annotations

import logging
from typing import Protocol

from ..market_data import PriceBar
from .errors import NoMarketDataError, VendorError, VendorNotConfiguredError, VendorUnavailableError

logger = logging.getLogger(__name__)


class OHLCVVendor(Protocol):
    name: str

    def fetch_bars(self, symbol: str, start: str, end: str) -> list[PriceBar]: ...


class OHLCVRouter:
    """Try each vendor in order; the first one with usable bars wins.

    An unavailable vendor is skipped. If every vendor answered "no data", that
    is raised as ``NoMarketDataError``; if any was unreachable, the result is
    ``VendorUnavailableError`` because the absence was never confirmed.
    """

    def __init__(self, vendors: list[OHLCVVendor]):
        if not vendors:
            raise ValueError("at least one vendor is required")
        self.vendors = vendors

    def fetch_bars(self, symbol: str, start: str, end: str) -> tuple[list[PriceBar], str]:
        unavailable: list[str] = []
        no_data: NoMarketDataError | None = None
        for vendor in self.vendors:
            try:
                return vendor.fetch_bars(symbol, start, end), vendor.name
            except VendorUnavailableError as exc:
                logger.warning("%s unavailable for %s: %s", vendor.name, symbol, exc)
                unavailable.append(f"{vendor.name}: {exc}")
            except NoMarketDataError as exc:
                no_data = exc
            except VendorError as exc:
                unavailable.append(f"{vendor.name}: {exc}")
        if unavailable:
            raise VendorUnavailableError("; ".join(unavailable))
        assert no_data is not None
        raise no_data


def default_ohlcv_router() -> OHLCVRouter:
    """Vendors in ``TRADING_PLATFORM_OHLCV_VENDORS`` order; Alpha Vantage only with a key, Robinhood only
    with a Robinhood MCP sign-in."""
    import os

    from .config import vendor_order
    from .vendors.yahoo import YahooOHLCVVendor

    disabled = {v.strip().lower() for v in os.getenv("TRADING_PLATFORM_DISABLED_VENDORS", "").split(",")}
    vendors = []
    for name in vendor_order("ohlcv"):
        if name == "yfinance" and name not in disabled:
            vendors.append(YahooOHLCVVendor())
        elif name == "alpha_vantage" and name not in disabled and os.getenv("ALPHA_VANTAGE_API_KEY"):
            from .vendors.alpha_vantage import AlphaVantageOHLCVVendor

            vendors.append(AlphaVantageOHLCVVendor())
        elif name == "robinhood" and name not in disabled:
            from ..broker_factory import robinhood_credentials_available

            if robinhood_credentials_available():
                from .vendors.robinhood import RobinhoodResearchVendor

                vendors.append(RobinhoodResearchVendor.from_env())
    if not vendors:
        raise VendorNotConfiguredError("no configured OHLCV vendor is enabled and available")
    return OHLCVRouter(vendors)
