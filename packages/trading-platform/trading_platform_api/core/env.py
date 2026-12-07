"""Read typed settings from the environment, the same way everywhere."""

import os

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


def env_flag(name: str, default: bool, invalid: bool | None = None) -> bool:
    """A yes/no setting: 1/true/yes/on or 0/false/no/off.

    Unset or empty is ``default``. Any other value is ``invalid`` when given, else
    ``default``; a safety switch passes ``invalid=False`` so a typo never turns it on.
    """
    raw = os.getenv(name, "").strip().lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    if raw and invalid is not None:
        return invalid
    return default


def env_int(name: str, default: int | None) -> int | None:
    """A whole number of at least 0; unset or empty is ``default``."""
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    value = int(raw)
    if value < 0:
        raise ValueError(f"{name} must be >= 0")
    return value


def env_float(name: str, default: float | None) -> float | None:
    """A number; unset or empty is ``default``."""
    raw = os.getenv(name)
    return default if raw is None or raw == "" else float(raw)
