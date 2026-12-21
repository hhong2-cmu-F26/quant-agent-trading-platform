"""Daily OHLC fills. Callers supply only the next eligible bar."""

from dataclasses import dataclass
from math import isfinite
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field


class Costs(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)
    model: Literal["bps", "volume_share"] = "bps"
    bps: float = Field(default=5, ge=0, lt=10000)
    participation: float = Field(default=0.025, gt=0, le=1)
    price_impact: float = Field(default=0.1, ge=0, lt=1)


@dataclass(frozen=True)
class Fill:
    quantity: float
    price: float
    fee: float
    cost: float


def fill(bar, order, costs, used=0):
    """Limits bound execution price. Any remaining cost is a separate fee."""
    side, qty, limit = order
    if not all(
        isfinite(x) and x > 0
        for x in (bar.open, bar.close, bar.low, bar.high, bar.volume, qty)
    ):
        return None
    buy = side == "buy"
    base = bar.open
    if limit is not None:
        if (
            not isfinite(limit)
            or limit <= 0
            or (bar.low > limit if buy else bar.high < limit)
        ):
            return None
        base = min(base, limit) if buy else max(base, limit)
    rate = costs.bps / 10000
    if costs.model == "volume_share":
        qty = min(qty, bar.volume * costs.participation - used)
        if qty <= 0:
            return None
        rate = costs.price_impact * ((used + qty) / bar.volume) ** 2
    shift = base * rate
    price = base + shift if buy else base - shift
    if limit is not None:
        price = min(price, limit) if buy else max(price, limit)
    return Fill(qty, price, max(0, shift - abs(base - price)) * qty, shift * qty)


def split(bar):
    return (bar.split_ratio or 1) if bar.price_basis == "as_traded" else 1


def adjusted(bars):
    """Rebase to shares at the end of this window, never a later split."""
    factor = 1
    result = []
    for b in reversed(bars):
        result.append(
            b
            if factor == 1
            else b.model_copy(
                update={
                    "open": b.open / factor,
                    "high": b.high / factor,
                    "low": b.low / factor,
                    "close": b.close / factor,
                    "volume": b.volume * factor,
                }
            )
        )
        factor *= split(b)
    return result[::-1]
