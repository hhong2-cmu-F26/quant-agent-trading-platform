from __future__ import annotations

from typing import Any

from ..core.models import ObservationRecord, ObservationStatus, utc_now
from ..core.store import Repository


class ObservationService:
    """Tracks strategy ideas that must stay out of live trading until reviewed."""

    def __init__(self, store: Repository):
        self.store = store

    def record(self, record: ObservationRecord) -> ObservationRecord:
        saved = self.store.save_observation(
            record.model_copy(
                update={
                    "symbol": record.symbol.strip().upper(),
                    "status": ObservationStatus.OBSERVING,
                    "updated_at": utc_now(),
                }
            )
        )
        self.store.audit(
            "observation_recorded",
            observation_id=saved.id,
            symbol=saved.symbol,
            strategy_id=saved.strategy_id,
            trigger_kind=saved.trigger_kind,
        )
        return saved

    def update_follow_up(
        self,
        observation_id: str,
        follow_up: dict[str, Any],
        *,
        status: ObservationStatus | None = None,
    ) -> ObservationRecord:
        record = self.store.get_observation(observation_id)
        if not record:
            raise ValueError("observation not found")
        updates: dict[str, Any] = {
            "follow_up": {**record.follow_up, **follow_up},
            "updated_at": utc_now(),
        }
        if status is not None:
            updates["status"] = status
        saved = self.store.save_observation(record.model_copy(update=updates))
        self.store.audit(
            "observation_updated",
            observation_id=saved.id,
            status=saved.status,
            follow_up_keys=list(follow_up.keys()),
        )
        return saved

    def list(
        self, status: str | None = None, symbol: str | None = None, limit: int = 50
    ) -> list[ObservationRecord]:
        return self.store.list_observations(status=status, symbol=symbol, limit=limit)
