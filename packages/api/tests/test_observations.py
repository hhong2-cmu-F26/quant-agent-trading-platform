import sys
from pathlib import Path

API_DIR = Path(__file__).resolve().parents[1]
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from trading_platform_api.core.models import ObservationRecord, ObservationStatus
from trading_platform_api.ops.observations import ObservationService
from trading_platform_api.core.sqlite_store import SQLiteStore
from trading_platform_api.core.store import InMemoryStore


def test_observation_service_records_and_updates_follow_up():
    store = InMemoryStore()
    service = ObservationService(store)

    record = service.record(
        ObservationRecord(
            symbol="aapl",
            strategy_id="momentum_v2_candidate",
            trigger_kind="volume_breakout",
            timeframe="1h",
            risk_level="medium",
            rationale="candidate rule should be observed before live use",
            evidence={"volume_ratio": 2.4},
        )
    )
    updated = service.update_follow_up(
        record.id,
        {"forward_24h_return_pct": 1.25, "would_hit_stop": False},
        status=ObservationStatus.PROMOTED,
    )

    assert record.symbol == "AAPL"
    assert updated.status == ObservationStatus.PROMOTED
    assert updated.follow_up["forward_24h_return_pct"] == 1.25
    assert store.list_audit_events()[0]["event_type"] == "observation_recorded"
    assert store.list_audit_events()[1]["event_type"] == "observation_updated"


def test_sqlite_store_persists_observation_records(tmp_path):
    store = SQLiteStore(tmp_path / "platform.db")
    record = store.save_observation(
        ObservationRecord(
            symbol="msft",
            strategy_id="shape_filter_candidate",
            trigger_kind="pattern_watch",
        )
    )

    reloaded = SQLiteStore(tmp_path / "platform.db")

    assert reloaded.get_observation(record.id).symbol == "MSFT"
    assert reloaded.list_observations(status="observing")[0].id == record.id
