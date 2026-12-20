import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from trading_platform_api.broker.factory import build_broker_gateway_from_env
from trading_platform_api.broker.gateway import MockRobinhoodGateway
from trading_platform_api.broker.halt import HaltGuard, TradingHalted
from trading_platform_api.core.auth import ApiTokenMiddleware
from trading_platform_api.core.models import PortfolioPosition
from trading_platform_api.core.sqlite_store import SQLiteStore
from trading_platform_api.ops.daily_review import DailyReviewService
from trading_platform_api.trading.live_safety import LiveSafetyService


def test_manual_halt_and_scope_across_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_BROKER_GATEWAY", "mock")
    path = tmp_path / "book.db"
    guard = HaltGuard(SQLiteStore(path))
    guard.halt("cli", "reason", scoped=True)
    HaltGuard(SQLiteStore(path), "paper").check()
    broker = build_broker_gateway_from_env(SQLiteStore(path))
    with pytest.raises(TradingHalted):
        asyncio.run(broker.place_equity_order(None))
    assert not broker.placed
    asyncio.run(broker.get_positions())
    (tmp_path / "HALT").touch()
    assert guard.resume(
        "api", "verified", guard.status()["versions"]["HALT.mock"], scoped=True
    )["flags"] == ["HALT"]
    with pytest.raises(TradingHalted):
        broker.check_halt()
    guard.resume("api", "verified", guard.status()["versions"]["HALT"])
    broker.check_halt()


def test_orphan_halts_and_appears_in_daily_report(tmp_path):
    store = SQLiteStore(tmp_path / "book.db")
    broker = MockRobinhoodGateway(
        positions=[PortfolioPosition(symbol="X", quantity=1, average_price=5)]
    )
    asyncio.run(LiveSafetyService(store, broker).check())
    assert (tmp_path / "HALT").is_file()
    with pytest.raises(TradingHalted):
        broker.check_halt()
    report = DailyReviewService(store).generate()
    assert report.risk_summary["trading_halt"]["halted"]
    assert "Trading halted" in report.anomalies[0]


@pytest.mark.parametrize("token", ["", "secret"])
def test_operator_routes_require_token_and_reason(tmp_path, monkeypatch, token):
    from trading_platform_api.api import ops

    store = SQLiteStore(tmp_path / "book.db")
    monkeypatch.setattr(ops.wiring, "repository", store)
    app = FastAPI()
    app.add_middleware(ApiTokenMiddleware, token=token, broker_mode="mock")
    app.include_router(ops.router)
    client = TestClient(app)
    body = {"reason": "investigate"}
    assert client.post("/live/halt", json=body).status_code in {401, 403}
    if not token:
        return
    client.headers["authorization"] = "Bearer secret"
    assert client.post("/live/halt", json=body).json()["halted"]
    assert client.post("/live/resume", json={"reason": "  "}).status_code == 422
    assert client.get("/live/halt").json()["halted"]
    version = client.get("/live/halt").json()["versions"]["HALT"]
    assert not client.post(
        "/live/resume", json={"reason": "resolved", "version": version}
    ).json()["halted"]
    events = store.list_audit_events()
    assert [event["event_type"] for event in events] == [
        "trading_halted",
        "trading_resume_requested",
        "trading_resumed",
    ]
    assert events[-1]["payload"]["reason"] == "resolved"
    assert events[-1]["payload"]["actor"].startswith("api:")


def test_stale_resume_cannot_clear_new_incident(tmp_path):
    guard = HaltGuard(SQLiteStore(tmp_path / "state.db"))
    old = guard.halt("operator", "first")["versions"]["HALT"]
    guard.resume("operator", "resolved", old)
    guard.halt("worker", "new mismatch")
    with pytest.raises(ValueError, match="halt changed"):
        guard.resume("operator", "duplicate", old)
    assert guard.status()["halted"]


def test_storeless_gateway_blocks_missing_volume(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DB_PATH", str(tmp_path / "missing" / "db"))
    with pytest.raises(TradingHalted):
        MockRobinhoodGateway().check_halt()


def test_reassert_and_manual_halt_during_resume(tmp_path, monkeypatch):
    guard = HaltGuard(SQLiteStore(tmp_path / "state.db"))
    old = guard.halt("cli", "first")["versions"]["HALT"]
    current = guard.halt("cli", "again")["versions"]["HALT"]
    assert current != old
    with pytest.raises(ValueError, match="halt changed"):
        guard.resume("operator", "duplicate", old)
    clear = guard._clear

    def replace_before_claim(flag, version):
        (tmp_path / flag).write_text("manual")
        clear(flag, version)

    monkeypatch.setattr(guard, "_clear", replace_before_claim)
    with pytest.raises(ValueError, match="halt changed"):
        guard.resume("operator", "stale", current)
    with pytest.raises(TradingHalted):
        guard.check()
