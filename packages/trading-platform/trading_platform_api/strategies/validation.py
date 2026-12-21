"""Reproducible one-sided randomization and percentile bootstrap diagnostics."""

from collections import defaultdict
from math import sqrt, isfinite
from random import Random
from statistics import fmean

DRAWS = 999


def sharpe(sample, periods):
    mu = fmean(sample)
    variance = sum((v - mu) ** 2 for v in sample) / (len(sample) - 1)
    return mu * sqrt(periods / variance) if variance > 0 else None


def diagnostics(returns, comparison, folds, *, periods=252):
    observed, random_return = comparison
    rng = Random(42)
    p = interval = None
    draws = []
    if random_return and returns:
        draws = [v for _ in range(DRAWS) if (v := random_return(rng)) is not None]
        if len(draws) >= DRAWS * 0.9:
            p = (1 + sum(v >= observed - 1e-12 for v in draws)) / (len(draws) + 1)
    if len(returns) >= 5 and sharpe(returns, periods) is not None:
        values = sorted(
            x
            for _ in range(DRAWS)
            if (x := sharpe(rng.choices(returns, k=len(returns)), periods)) is not None
        )
        if len(values) >= DRAWS * 0.9:
            interval = [values[int(len(values) * q)] for q in (0.025, 0.975)]
    return {
        "permutation_p": p,
        "sharpe_95": interval,
        "periods_per_year": periods,
        "observations": len(returns),
        "draws": DRAWS,
        "valid_permutations": len(draws),
        "walk_forward": {
            "folds": folds,
            "positive": sum(f["return"] > 0 for f in folds),
            "total": len(folds),
        },
    }


def windows(n):
    # Expanding history, three disjoint held-out windows after initial training.
    if n >= 4:
        for i in range(1, 4):
            yield n * i // 4, n * (i + 1) // 4


def decisions(outcomes):
    # Preserve each symbol's buy/sell/hold counts while shuffling decision dates.
    from ..research.evals.evaluation import DIRECTION

    groups = defaultdict(list)
    dates = sorted({o.trade_date for o in outcomes})
    for o in outcomes:
        groups[o.symbol].append(
            (DIRECTION.get(o.rating, 0), o.trade_date, o.alpha_return)
        )

    def by_date(rng=None):
        daily = defaultdict(list)
        for rows in groups.values():
            signs = [r[0] for r in rows]
            if rng is not None:
                rng.shuffle(signs)
            for direction, (_, day, alpha) in zip(signs, rows, strict=True):
                daily[day].append(direction * alpha)
        return [fmean(daily[d]) for d in dates]

    returns = by_date()
    folds = [
        {
            "train_end": dates[a - 1],
            "test_start": dates[a],
            "test_end": dates[b - 1],
            "return": fmean(returns[a:b]),
        }
        for a, b in windows(len(dates))
    ]
    result = diagnostics(
        returns,
        (fmean(returns) if returns else 0, lambda rng: fmean(by_date(rng))),
        folds,
        periods=1,
    )
    result["basis"] = "directional_alpha_per_decision_date"
    return result


def proven(v):
    p = v.get("permutation_p")
    ci = v.get("sharpe_95")
    walk = v.get("walk_forward") or {}
    folds = walk.get("folds") or []
    return bool(
        v.get("basis") == "daily_portfolio"
        and not v.get("limitations")
        and v.get("round_trips", 0) >= 2
        and isinstance(p, (float, int))
        and 0 < p <= 0.05
        and ci
        and len(ci) == 2
        and all(isfinite(x) for x in ci)
        and 0 < ci[0] <= ci[1]
        and len(folds) >= 3
        and sum(f["return"] > 0 for f in folds) > len(folds) / 2
    )


def require_proven(record):
    if (
        not proven(record.validation)
        or record.validation.get("basis") != "daily_portfolio"
    ):
        raise ValueError("promotion requires a proven portfolio backtest")
