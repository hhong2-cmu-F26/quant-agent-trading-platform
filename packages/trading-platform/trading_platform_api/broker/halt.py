"""Out-of-process stop for ordinary orders. Protective exits remain available."""

import os
from pathlib import Path

from ..core.paths import default_data_dir


class TradingHalted(ValueError):
    """Raised only before dispatch, so no broker order needs cancelling."""


def broker_name():
    mode = os.getenv("TRADING_PLATFORM_BROKER_GATEWAY", "mock").strip().lower()
    if mode in {"mcp", "robinhood", "robinhood_mcp"}:
        return "robinhood_mcp"
    return "paper" if mode == "paper" else "mock"


class HaltGuard:
    def __init__(self, store=None, broker=None):
        self.store = store
        self.broker = broker or broker_name()
        if store is None:
            path = (
                os.getenv("TRADING_PLATFORM_DB_PATH")
                or default_data_dir() / "trading_platform.db"
            )
        else:
            path = getattr(store, "path", None)
        self.directory = Path(path).absolute().parent if path else None
        if self.directory is None and not hasattr(store, "_halt_flags"):
            store._halt_flags = set()

    def _flag(self, scoped):
        return f"HALT.{self.broker}" if scoped else "HALT"

    def _present(self, flag):
        if self.directory is None:
            return flag in self.store._halt_flags
        try:
            (self.directory / flag).lstat()
        except FileNotFoundError:
            return self.store is not None and not self.directory.is_dir()
        except OSError:
            return True
        return True

    def status(self):
        flags = [self._flag(scope) for scope in (False, True)]
        active = [flag for flag in flags if self._present(flag)]
        return {"halted": bool(active), "flags": active, "broker": self.broker}

    def check(self):
        if self.status()["halted"]:
            raise TradingHalted("trading_halted")

    def halt(self, actor, reason, scoped=False):
        flag = self._flag(scoped)
        if self.directory is None:
            if flag in self.store._halt_flags:
                return self.status()
            self.store._halt_flags.add(flag)
        else:
            # Stop first, even if audit storage is locked.
            try:
                with (self.directory / flag).open("xb"):
                    pass
            except FileExistsError:
                return self.status()
        self.store.audit("trading_halted", actor=actor, reason=reason, flag=flag)
        return self.status()

    def resume(self, actor, reason, scoped=False):
        if not reason.strip():
            raise ValueError("reason required")
        flag = self._flag(scoped)
        self.store.audit(
            "trading_resume_requested", actor=actor, reason=reason, flag=flag
        )
        if self.directory is None:
            self.store._halt_flags.discard(flag)
        else:
            (self.directory / flag).unlink(missing_ok=True)
        self.store.audit(
            "trading_resumed",
            actor=actor,
            reason=reason,
            flag=flag,
            halted=self.status()["halted"],
        )
        return self.status()
