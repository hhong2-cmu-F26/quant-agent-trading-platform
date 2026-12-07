"""What the tests' record builders share: defaults that keyword fields override."""

from types import SimpleNamespace
from typing import Any

REQUIRED = object()  # a default meaning the caller must give the field


def with_defaults(defaults: dict[str, Any], fields: dict[str, Any]) -> SimpleNamespace:
    """``defaults`` overridden by ``fields``.

    An unknown or missing required field raises TypeError, as a misspelled or
    missing keyword argument would.
    """
    unknown = sorted(set(fields) - set(defaults))
    if unknown:
        raise TypeError(f"unexpected fields: {', '.join(unknown)}")
    merged = {**defaults, **fields}
    missing = sorted(k for k, v in merged.items() if v is REQUIRED)
    if missing:
        raise TypeError(f"missing fields: {', '.join(missing)}")
    return SimpleNamespace(**merged)
