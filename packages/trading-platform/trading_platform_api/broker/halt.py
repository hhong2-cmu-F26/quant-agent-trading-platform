"""Out-of-process stop for ordinary orders. Protective exits remain available."""

import os
from pathlib import Path
from threading import RLock
from uuid import uuid4

from ..core.paths import default_data_dir
from ..data.files import locked

_MEMORY_LOCK = RLock()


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
            store._halt_flags = {}

    def _flag(self, scoped):
        return f"HALT.{self.broker}" if scoped else "HALT"

    def _version(self, flag):
        if self.directory is None:
            return self.store._halt_flags.get(flag)
        try:
            stat = (self.directory / flag).lstat()
            return f"{stat.st_ino}-{stat.st_mtime_ns}-{stat.st_ctime_ns}"
        except FileNotFoundError:
            return None if self.directory.is_dir() else "unavailable"
        except OSError:
            return "unavailable"

    def status(self):
        flags = [self._flag(scope) for scope in (False, True)]
        active = {flag: version for flag in flags if (version := self._version(flag))}
        return {
            "halted": bool(active),
            "flags": list(active),
            "versions": active,
            "broker": self.broker,
        }

    def check(self):
        if self.status()["halted"]:
            raise TradingHalted("trading_halted")

    def _lock(self, flag):
        return locked(self.directory / flag) if self.directory else _MEMORY_LOCK

    def halt(self, actor, reason, scoped=False):
        flag = self._flag(scoped)
        # Never wait on SQLite while holding the file lock.
        with self._lock(flag):
            if self.directory is None:
                self.store._halt_flags[flag] = uuid4().hex
            else:
                path = self.directory / flag
                try:
                    with path.open("xb"):
                        pass
                except FileExistsError:
                    os.utime(path, follow_symlinks=False)
        self.store.audit("trading_halted", actor=actor, reason=reason, flag=flag)
        return self.status()

    def resume(self, actor, reason, version, *, scoped=False):
        if not reason.strip():
            raise ValueError("reason required")
        flag = self._flag(scoped)
        self.store.audit(
            "trading_resume_requested",
            actor=actor,
            reason=reason,
            flag=flag,
            version=version,
        )
        with self._lock(flag):
            if (
                not version
                or version == "unavailable"
                or self._version(flag) != version
            ):
                raise ValueError("halt changed, refresh status before resuming")
            if self.directory is None:
                del self.store._halt_flags[flag]
            else:
                (self.directory / flag).unlink()
        result = self.status()
        self.store.audit(
            "trading_resumed",
            actor=actor,
            reason=reason,
            flag=flag,
            halted=result["halted"],
        )
        return result
