from __future__ import annotations

from typing import Any
from threading import RLock
from ..data.files import locked

_MEMORY = RLock()

from ..core.models import (
    ParameterChangeStatus,
    StrategyParameterChange,
    StrategyParameterSnapshot,
    utc_now,
)
from ..core.store import Repository


class ParameterGovernanceService:
    """Auditable strategy parameter approval workflow."""

    REQUIRED_NUMERIC_FIELDS = {
        "min_momentum",
        "max_volatility",
        "target_notional",
        "limit_price_buffer_pct",
    }

    def __init__(self, store: Repository):
        self.store = store

    def create_snapshot(
        self,
        strategy_id: str,
        parameters: dict[str, Any],
        *,
        source: str = "manual",
        active: bool = False,
    ) -> StrategyParameterSnapshot:
        strategy_id = self._strategy_id(strategy_id)
        cleaned = self._validate_parameters(parameters, strategy_id)
        if active and (
            strategy_id == "discovery_v1" or self._requires_approval(strategy_id)
        ):
            raise ValueError(
                f"{strategy_id} parameters become active only through an approved change"
            )
        if active:
            self._deactivate_strategy(strategy_id)
        snapshot = self.store.save_parameter_snapshot(
            StrategyParameterSnapshot(
                strategy_id=strategy_id,
                parameters=cleaned,
                source=source,
                active=active,
            )
        )
        self.store.audit(
            "parameter_snapshot_created",
            snapshot_id=snapshot.id,
            strategy_id=strategy_id,
            active=active,
        )
        return snapshot

    def propose(
        self, draft: StrategyParameterChange, *, registry=False
    ) -> StrategyParameterChange:
        """Validate and save a proposed change: its strategy, parameters, rationale,
        evidence and proposer; it is saved as proposed whatever status it carries."""
        strategy_id = self._strategy_id(draft.strategy_id)
        if strategy_id.startswith("registry/") != registry:
            raise ValueError("use the registry change endpoint")
        cleaned = self._validate_parameters(draft.proposed_parameters, strategy_id)
        change = self.store.save_parameter_change(
            draft.model_copy(
                update={
                    "strategy_id": strategy_id,
                    "proposed_parameters": cleaned,
                    "status": ParameterChangeStatus.PROPOSED,
                }
            )
        )
        self.store.audit(
            "parameter_change_proposed", change_id=change.id, strategy_id=strategy_id
        )
        return change

    def _lock(self):
        path = getattr(self.store, "path", None)
        return locked(f"{path}.parameters") if path else _MEMORY

    def approve_weekly(self, change, snapshot):
        from ..research.parameters import active_research_parameters

        with self._lock():
            saved = self._get_change(change.id)
            if (
                active_research_parameters(self.store)[1] != snapshot
                or saved.proposed_parameters != change.proposed_parameters
            ):
                raise ValueError("baseline or draft changed during replay")
            return self._approve(change.id, approved_by="retro.weekly")

    def approve(
        self, change_id: str, *, approved_by: str | None = None
    ) -> StrategyParameterChange:
        with self._lock():
            return self._approve(change_id, approved_by=approved_by)

    def _approve(
        self, change_id: str, *, approved_by: str | None = None, registry=False
    ) -> StrategyParameterChange:
        change = self._get_change(change_id)
        if change.status != ParameterChangeStatus.PROPOSED:
            raise ValueError("parameter change is not proposed")
        if change.strategy_id.startswith("registry/") and not registry:
            raise ValueError("use authenticated registry approval")
        if change.strategy_id == "discovery_v1":
            if not (approved_by or "").strip():
                raise ValueError("discovery weights require named approval")
            self._validate_parameters(change.proposed_parameters, change.strategy_id)
        eval_id = None
        if self._requires_approval(change.strategy_id):
            from ..research.evals.golden_eval import comparison_evidence, require_eval

            record = require_eval(self.store, change)
            eval_id = record.id
            # The eval it was measured against, kept with the approval.
            change.evidence = {
                **change.evidence,
                **comparison_evidence(self.store, change, record),
            }
        self._deactivate_strategy(change.strategy_id)
        snapshot = self.store.save_parameter_snapshot(
            StrategyParameterSnapshot(
                strategy_id=change.strategy_id,
                parameters=change.proposed_parameters,
                source="approved_change",
                active=True,
                approved_change_id=change.id,
            )
        )
        change.status = ParameterChangeStatus.APPROVED
        change.approved_by = approved_by
        change.approved_snapshot_id = snapshot.id
        change.updated_at = utc_now()
        saved = self.store.save_parameter_change(change)
        self.store.audit(
            "parameter_change_approved",
            change_id=change.id,
            snapshot_id=snapshot.id,
            strategy_id=change.strategy_id,
            eval_id=eval_id,
        )
        return saved

    def reject(
        self, change_id: str, *, reason: str = "", approved_by: str | None = None
    ) -> StrategyParameterChange:
        change = self._get_change(change_id)
        if change.status != ParameterChangeStatus.PROPOSED:
            raise ValueError("parameter change is not proposed")
        change.status = ParameterChangeStatus.REJECTED
        change.approved_by = approved_by
        change.rejection_reason = reason
        change.updated_at = utc_now()
        saved = self.store.save_parameter_change(change)
        self.store.audit(
            "parameter_change_rejected",
            change_id=change.id,
            strategy_id=change.strategy_id,
            reason=reason,
        )
        return saved

    def active_snapshot(self, strategy_id: str) -> StrategyParameterSnapshot | None:
        snapshots = self.store.list_parameter_snapshots(
            strategy_id=self._strategy_id(strategy_id), active_only=True, limit=1
        )
        return snapshots[0] if snapshots else None

    def list_snapshots(
        self, strategy_id: str | None = None, active_only: bool = False, limit: int = 50
    ) -> list[StrategyParameterSnapshot]:
        return self.store.list_parameter_snapshots(
            strategy_id=strategy_id, active_only=active_only, limit=limit
        )

    def list_changes(
        self, strategy_id: str | None = None, status: str | None = None, limit: int = 50
    ) -> list[StrategyParameterChange]:
        return self.store.list_parameter_changes(
            strategy_id=strategy_id, status=status, limit=limit
        )

    def _deactivate_strategy(self, strategy_id: str) -> None:
        for snapshot in self.store.list_parameter_snapshots(
            strategy_id=strategy_id, active_only=True, limit=10_000
        ):
            snapshot.active = False
            self.store.save_parameter_snapshot(snapshot)

    def _get_change(self, change_id: str) -> StrategyParameterChange:
        change = self.store.get_parameter_change(change_id)
        if not change:
            raise ValueError("parameter change not found")
        return change

    def _strategy_id(self, strategy_id: str) -> str:
        normalized = strategy_id.strip()
        if not normalized:
            raise ValueError("strategy_id is required")
        return normalized

    @staticmethod
    def _requires_approval(strategy_id: str) -> bool:
        from ..research.parameters import is_research_strategy

        return is_research_strategy(strategy_id)

    def _validate_parameters(
        self, parameters: dict[str, Any], strategy_id: str = ""
    ) -> dict[str, Any]:
        if strategy_id == "discovery_v1":
            from ..ops.discovery import validate_weights

            return validate_weights(parameters)
        if not parameters:
            raise ValueError("parameters are required")
        if self._requires_approval(strategy_id):
            from ..research.parameters import validate_research_parameters

            return validate_research_parameters(parameters)
        cleaned = dict(parameters)
        for field in self.REQUIRED_NUMERIC_FIELDS.intersection(cleaned):
            value = float(cleaned[field])
            if value < 0:
                raise ValueError(f"{field} must be non-negative")
            cleaned[field] = value
        if "max_volatility" in cleaned and cleaned["max_volatility"] <= 0:
            raise ValueError("max_volatility must be positive")
        if "target_notional" in cleaned and cleaned["target_notional"] <= 0:
            raise ValueError("target_notional must be positive")
        return cleaned
