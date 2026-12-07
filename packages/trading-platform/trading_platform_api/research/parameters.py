"""Research settings that change only through parameter approval.

The research strategy (``llm_multi_agent_v1``) has a fixed set of parameters an
operator may change: which models run, which analysts take part, how long the
debates go, and how the bridge sizes and protects orders. A change is proposed,
approved, and only then becomes the active snapshot that every research run and
bridge plan reads. Env settings remain the defaults underneath.

Validation is strict: an unknown key or an out-of-range value is rejected, so a
typo can't silently leave a setting at its default.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from ..core.store import Repository
from .bridge.plan import STRATEGY_ID, BridgeConfig
from .credit.ledger import (
    CREDIT_MODE_KEY,
    CREDIT_NUMBER_KEYS,
    validate_credit_parameters,
)
from .graph.build import DEFAULT_ANALYSTS, ResearchGraphConfig

MODEL_KEYS = ("deep_model", "quick_model")
ROUND_KEYS = {
    "max_debate_rounds": (1, 5),
    "max_risk_rounds": (1, 5),
    "max_tool_rounds": (1, 20),
}
# Bridge settings: (low, high) bounds, inclusive.
BRIDGE_KEYS = {
    "target_notional": (1.0, 1_000_000.0),
    "overweight_fraction": (0.0, 1.0),
    "underweight_fraction": (0.0, 1.0),
    "limit_price_buffer_pct": (0.0, 5.0),
    "max_entry_deviation_pct": (0.0, 20.0),
    "default_max_loss_pct": (0.5, 50.0),
    "max_stop_distance_pct": (0.5, 50.0),
}
# Evidence gate (research/tools/evidence.py): the share of claims that must cite valid evidence.
GATE_KEYS = {"evidence_min_cited_share": (0.0, 1.0)}
# Dynamic specialists (research/planner.py): "fixed" runs the approved analysts every
# time; "dynamic" lets a planner narrow them per symbol and day.
SELECTION_KEY = "analyst_selection"
SELECTION_MODES = ("fixed", "dynamic")
ALLOWED_KEYS = {
    *MODEL_KEYS,
    "analysts",
    SELECTION_KEY,
    *ROUND_KEYS,
    *BRIDGE_KEYS,
    *GATE_KEYS,
    CREDIT_MODE_KEY,
    *CREDIT_NUMBER_KEYS,
}


def is_research_strategy(strategy_id: str) -> bool:
    return strategy_id.strip() == STRATEGY_ID


def validate_research_parameters(parameters: dict[str, Any]) -> dict[str, Any]:
    """The cleaned parameters; the first invalid one raises ValueError.

    Each setting group has its own validator, run in a fixed order.
    """
    unknown = sorted(set(parameters) - ALLOWED_KEYS)
    if unknown:
        raise ValueError(
            f"unknown research parameters: {', '.join(unknown)} "
            f"(allowed: {', '.join(sorted(ALLOWED_KEYS))})"
        )
    cleaned: dict[str, Any] = {}
    for validate in (
        _clean_models,
        _clean_analysts,
        _clean_selection,
        _clean_rounds,
        _clean_bounded,
    ):
        cleaned |= validate(parameters)
    if (
        "default_max_loss_pct" in cleaned
        and "max_stop_distance_pct" in cleaned
        and cleaned["default_max_loss_pct"] > cleaned["max_stop_distance_pct"]
    ):
        raise ValueError("default_max_loss_pct can't be above max_stop_distance_pct")
    cleaned.update(validate_credit_parameters(parameters))
    return cleaned


def _clean_models(parameters: dict[str, Any]) -> dict[str, Any]:
    cleaned = {}
    for key in MODEL_KEYS:
        if key in parameters:
            value = str(parameters[key] or "").strip()
            if not value:
                raise ValueError(f"{key} must be a model name")
            cleaned[key] = value
    return cleaned


def _clean_analysts(parameters: dict[str, Any]) -> dict[str, Any]:
    if "analysts" not in parameters:
        return {}
    analysts = parameters["analysts"]
    if isinstance(analysts, str):
        analysts = analysts.split(",")
    analysts = [str(a).strip() for a in analysts or [] if str(a).strip()]
    bad = sorted(set(analysts) - set(DEFAULT_ANALYSTS))
    if not analysts or bad:
        raise ValueError(
            f"analysts must be a non-empty subset of {', '.join(DEFAULT_ANALYSTS)}"
        )
    return {"analysts": list(dict.fromkeys(analysts))}


def _clean_selection(parameters: dict[str, Any]) -> dict[str, Any]:
    if SELECTION_KEY not in parameters:
        return {}
    mode = str(parameters[SELECTION_KEY] or "").strip().lower()
    if mode not in SELECTION_MODES:
        raise ValueError(f"{SELECTION_KEY} must be one of {', '.join(SELECTION_MODES)}")
    return {SELECTION_KEY: mode}


def _clean_rounds(parameters: dict[str, Any]) -> dict[str, Any]:
    cleaned = {}
    for key, (low, high) in ROUND_KEYS.items():
        if key in parameters:
            value = parameters[key]
            if isinstance(value, bool) or float(value) != int(float(value)):
                raise ValueError(f"{key} must be a whole number")
            value = int(float(value))
            if not low <= value <= high:
                raise ValueError(f"{key} must be between {low} and {high}")
            cleaned[key] = value
    return cleaned


def _clean_bounded(parameters: dict[str, Any]) -> dict[str, Any]:
    """Bridge and evidence-gate numbers, each within its inclusive bounds."""
    cleaned = {}
    for key, (low, high) in {**BRIDGE_KEYS, **GATE_KEYS}.items():
        if key in parameters:
            value = float(parameters[key])
            if not low <= value <= high:
                raise ValueError(f"{key} must be between {low:g} and {high:g}")
            cleaned[key] = value
    return cleaned


def active_research_parameters(store: Repository) -> tuple[dict[str, Any], str | None]:
    """The approved research parameters and the snapshot id, or ({}, None) when none is active."""
    snapshots = store.list_parameter_snapshots(
        strategy_id=STRATEGY_ID, active_only=True, limit=1
    )
    if not snapshots:
        return {}, None
    return dict(snapshots[0].parameters), snapshots[0].id


def apply_graph(
    config: ResearchGraphConfig, params: dict[str, Any]
) -> ResearchGraphConfig:
    changes: dict[str, Any] = {key: params[key] for key in ROUND_KEYS if key in params}
    if "analysts" in params:
        changes["analysts"] = tuple(params["analysts"])
    return replace(config, **changes) if changes else config


def apply_bridge(config: BridgeConfig, params: dict[str, Any]) -> BridgeConfig:
    changes = {key: params[key] for key in BRIDGE_KEYS if key in params}
    return replace(config, **changes) if changes else config
