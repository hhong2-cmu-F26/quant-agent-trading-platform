# Adapted from TradingAgents tradingagents/dataflows/router.py route_to_vendor (Apache-2.0, upstream 8b22d43).
# Modified for quant-agent-trading-platform. See third_party/README.md.
"""Try a data kind's vendors in their configured order; the first that serves wins.

Failures are raised as the typed vendor errors, which the research tools turn into
explicit "unavailable" / "no data" messages for the model:

* any vendor throttled or unreachable -> ``VendorUnavailableError`` (that vendor never
  said whether it has the symbol, so no other vendor's "no data" speaks for all)
* every vendor that answered had nothing -> the last ``NoMarketDataError``
* only unconfigured vendors (no key) -> ``VendorNotConfiguredError``

A vendor raising something untyped is logged and counted as unavailable, so one
broken source cannot end a run that another source could serve.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from .config import vendor_order
from .errors import NoMarketDataError, VendorNotConfiguredError, VendorUnavailableError

logger = logging.getLogger(__name__)


def first_available(kind: str, sources: dict[str, Callable[[], str]], order: tuple[str, ...] | None = None) -> str:
    chain = [name for name in (order or vendor_order(kind)) if name in sources]
    if not chain:
        raise VendorNotConfiguredError(f"no {kind} vendor is enabled (have: {', '.join(sources) or 'none'})")
    unavailable: list[str] = []
    no_data: NoMarketDataError | None = None
    not_configured: list[str] = []
    for name in chain:
        try:
            return sources[name]()
        except VendorUnavailableError as exc:
            logger.warning("%s vendor %s unavailable: %s", kind, name, exc)
            unavailable.append(f"{name}: {exc}")
        except VendorNotConfiguredError as exc:
            not_configured.append(f"{name}: {exc}")
        except NoMarketDataError as exc:
            no_data = exc
        except Exception as exc:  # noqa: BLE001 - see module docstring
            logger.warning("%s vendor %s failed: %s", kind, name, exc)
            unavailable.append(f"{name}: {type(exc).__name__}: {exc}")
    if unavailable:
        raise VendorUnavailableError("; ".join(unavailable))
    if no_data is not None:
        raise no_data
    raise VendorNotConfiguredError("; ".join(not_configured))
