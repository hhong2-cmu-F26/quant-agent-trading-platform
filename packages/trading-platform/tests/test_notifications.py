from datetime import timedelta
from unittest.mock import AsyncMock, Mock

import pytest

from trading_platform_api.broker.gateway import MockRobinhoodGateway
from trading_platform_api.broker.halt import HaltGuard
from trading_platform_api.core.models import (
    CreditTierState,
    OrderProposal,
    StrategyParameterChange,
    TradeApproval,
    utc_now,
)
from trading_platform_api.core.sqlite_store import SQLiteStore
from trading_platform_api.ops import notifications
from trading_platform_api.ops.daily_review import DailyReviewService
from trading_platform_api.ops.email_channel import dashboard_origin
from trading_platform_api.ops.notifications import Notifications
from trading_platform_api.ops.worker_service import (
    WorkerServiceConfig,
    build_service_from_env,
)
from trading_platform_api.trading.orders import OrderWorkflow
from trading_platform_api.trading.risk import RiskEngine

SECRET = "acct-0123456789-token"
URL = "https://trading.example.test"


def pump(tmp_path, channel):
    store = SQLiteStore(tmp_path / "state.db")
    flow = OrderWorkflow(store, RiskEngine(), MockRobinhoodGateway())
    return Notifications(flow, channel, URL)


def test_halt_and_review_from_api_process_persist_across_restarts(tmp_path):
    channel = Mock()
    app = SQLiteStore(tmp_path / "state.db")
    guard = HaltGuard(app)
    version = guard.halt(SECRET, SECRET)["versions"]["HALT"]
    DailyReviewService(app).generate(notes=SECRET)
    pump(tmp_path, channel).poll()
    text = channel.send.call_args.args[0]
    assert "Trading halted" in text and "Daily review" in text
    assert URL in text and SECRET not in text
    pump(tmp_path, channel).poll()
    assert channel.send.call_count == 1
    guard.resume(SECRET, SECRET, version)
    pump(tmp_path, channel).poll()
    assert "halt cleared" in channel.send.call_args.args[0]
    assert SECRET not in str(channel.send.call_args_list)


def test_manual_halt_and_partial_resume(tmp_path):
    channel = Mock()
    service = pump(tmp_path, channel)
    (tmp_path / "HALT").touch()
    service.poll()
    assert "Trading halted" in channel.send.call_args.args[0]
    guard = HaltGuard(service.workflow.store)
    state = guard.halt("operator", "test", scoped=True)
    guard.resume("operator", "reason", state["versions"]["HALT"])
    service.poll()
    text = channel.send.call_args.args[0]
    assert "remains halted" in text
    assert "Trading halt cleared" not in text


def test_safety_deduplicates_repeated_checks_and_retries_without_losing_events(
    tmp_path,
):
    channel = Mock()
    service = pump(tmp_path, channel)
    store = service.workflow.store

    def event(code):
        store.audit(
            "live_safety_checked", error_count=int(bool(code)), error_codes=[code]
        )

    event(SECRET)
    channel.send.side_effect = RuntimeError(SECRET)
    with pytest.raises(RuntimeError):
        service.poll()
    assert store.notification_state().cursor == 0
    channel.send.side_effect = None
    service.poll()
    assert SECRET not in str(channel.send.call_args_list)
    assert "safety check failed" in channel.send.call_args.args[0]
    event(SECRET)
    service.poll()
    assert channel.send.call_count == 2
    event("different")
    service.poll()
    event("")
    event("different")
    service.poll()
    assert channel.send.call_count == 4


def test_broker_deadlines_skip_expired_and_redact_all_broker_text(
    tmp_path, monkeypatch
):
    channel = Mock()
    service = pump(tmp_path, channel)
    now = utc_now()
    monkeypatch.setattr(notifications, "utc_now", lambda: now)
    monkeypatch.setenv("TRADING_PLATFORM_MAX_APPROVAL_AGE_MINUTES", "30")
    approvals = [
        TradeApproval(
            approval_id=SECRET,
            created_at=now - timedelta(minutes=27),
            expires_at=now + timedelta(hours=1),
            symbol=SECRET,
            title=SECRET,
            summary_lines=[SECRET],
            raw={"token": SECRET},
        ),
        TradeApproval(
            approval_id="b",
            created_at=now,
            expires_at=(now + timedelta(seconds=75)).replace(tzinfo=None),
        ),
        TradeApproval(approval_id="c", expires_at=now),
        TradeApproval(approval_id="d", state="declined"),
        TradeApproval(approval_id="e"),
    ]
    broker = service.workflow.broker
    broker.list_trade_approvals = AsyncMock(return_value=approvals)
    broker.decline_trade_approval = AsyncMock()
    service.poll()
    text = channel.send.call_args.args[0]
    assert "3m 0s" in text and "1m 15s" in text and "No deadline" in text
    assert text.count("broker app. ") >= 3
    assert SECRET not in text and SECRET not in str(
        service.workflow.store.notification_state()
    )
    broker.decline_trade_approval.assert_not_called()
    service.poll()
    assert channel.send.call_count == 1


def test_dashboard_approvals_and_broker_outage(tmp_path, monkeypatch, caplog):
    now = utc_now()
    monkeypatch.setattr(notifications, "utc_now", lambda: now)
    channel = Mock()
    service = pump(tmp_path, channel)
    store = service.workflow.store
    service.workflow.broker.list_trade_approvals = AsyncMock(
        side_effect=RuntimeError(SECRET)
    )
    decision = {"approved": True}
    order = OrderProposal(
        agent_id=SECRET,
        symbol=SECRET,
        side="buy",
        quantity=1,
        order_type="limit",
        limit_price=100,
        status="broker_reviewed",
        risk=decision,
        protection=decision,
        broker_review=decision,
        broker_reviewed_at=now - timedelta(minutes=15),
    )
    store.add_proposal(order)
    store.save_parameter_change(
        StrategyParameterChange(strategy_id=SECRET, rationale=SECRET)
    )
    store.save_credit_tier(CreditTierState(key=SECRET, pending_tier="standard"))
    service.poll()
    text = channel.send.call_args.args[0]
    assert "45m 0s" in text and "Parameter change" in text and "Credit tier" in text
    assert SECRET not in text and SECRET not in caplog.text
    assert store.get_proposal(order.id).status == "broker_reviewed"


@pytest.mark.parametrize(
    "value",
    [
        "http://example.org",
        "https://token@example.org",
        "https://example.org/secret",
        "https://example.org?key=x",
        "https://example.org#secret",
        r"https://example.org\@evil.com",
    ],
)
def test_unsafe_dashboard_links_rejected(value):
    with pytest.raises(ValueError):
        dashboard_origin(value)


def test_email_opt_in_and_tls(tmp_path, monkeypatch):
    flow = pump(tmp_path, Mock()).workflow
    assert Notifications.from_env(flow) is None
    for key, value in dict(
        NOTIFICATIONS="email",
        DASHBOARD_URL=URL,
        SMTP_HOST="smtp.example.test",
        SMTP_USER="operator",
        SMTP_PASSWORD=SECRET,
        EMAIL_FROM="alerts@example.test",
        EMAIL_TO="person@example.test",
    ).items():
        monkeypatch.setenv("TRADING_PLATFORM_" + key, value)
    from unittest.mock import MagicMock

    transport = MagicMock()
    monkeypatch.setattr("smtplib.SMTP_SSL", transport)
    service = Notifications.from_env(flow)
    flow.store.audit("live_safety_checked", error_count=1)
    service.poll()
    smtp = transport.return_value.__enter__.return_value
    smtp.login.assert_called_once_with("operator", SECRET)
    message = smtp.send_message.call_args.args[0]
    assert SECRET not in str(message)
    assert URL in message.get_content()
    assert transport.call_args.kwargs["context"].check_hostname


def test_invalid_email_settings_do_not_stop_worker(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("TRADING_PLATFORM_NOTIFICATIONS", "email")
    monkeypatch.setenv("TRADING_PLATFORM_DB_PATH", str(tmp_path / "book.db"))
    monkeypatch.setenv("TRADING_PLATFORM_BROKER_GATEWAY", "mock")
    monkeypatch.setenv("TRADING_PLATFORM_SMTP_HOST", SECRET)
    monkeypatch.setenv("TRADING_PLATFORM_SMTP_PORT", SECRET)
    worker = build_service_from_env(WorkerServiceConfig(max_iterations=1))
    assert worker.notifications is None
    assert worker.run().iterations == 1
    assert SECRET not in caplog.text


def test_background_poll_does_not_block_worker_or_log_smtp_errors(tmp_path, caplog):
    from threading import Event
    from trading_platform_api.ops.worker import AgentTaskWorker
    from trading_platform_api.ops.worker_service import WorkerService

    channel = Mock()
    service = pump(tmp_path, channel)
    store = service.workflow.store
    store.audit("live_safety_checked", error_count=1)
    entered, release = Event(), Event()

    def send(text):
        entered.set()
        release.wait(timeout=5)
        raise RuntimeError(SECRET)

    channel.send.side_effect = send
    worker = AgentTaskWorker(store)

    def run_once(limit):
        from trading_platform_api.ops.worker import TaskRunSummary

        assert entered.wait(timeout=3)
        release.set()
        return TaskRunSummary(processed=0, succeeded=0, failed=0)

    worker.run_once = run_once
    runner = WorkerService(
        worker, WorkerServiceConfig(max_iterations=1), notifications=service
    )
    assert runner.run().iterations == 1
    assert not any(thread.is_alive() for thread in service.threads)
    assert "Notification delivery failed" in caplog.text
    assert SECRET not in caplog.text
    assert store.notification_state().cursor == 0


def test_outdated_safety_fingerprint_does_not_suppress_recurrence(tmp_path):
    channel = Mock()
    service = pump(tmp_path, channel)
    store = service.workflow.store
    store.audit("live_safety_checked", error_count=1)
    service.poll()
    state = store.notification_state()
    state.safety_checked_at = utc_now() - timedelta(days=2)
    store.save_notification_state(state)
    store.audit("live_safety_checked", error_count=1)
    service.poll()
    assert channel.send.call_count == 2


def test_stalled_broker_does_not_stall_subsequent_local_alerts(tmp_path, monkeypatch):
    from threading import Event

    monkeypatch.setattr(notifications, "POLL_SECONDS", 0.02)
    channel = Mock()
    service = pump(tmp_path, channel)
    started, release, sent = Event(), Event(), Event()

    async def stalled():
        started.set()
        release.wait(timeout=5)
        return []

    service.workflow.broker.list_trade_approvals = stalled
    channel.send.side_effect = lambda text: sent.set()
    service.start()
    try:
        assert started.wait(timeout=2)
        HaltGuard(service.workflow.store).halt("operator", "reason")
        assert sent.wait(timeout=2)
        assert "Trading halted" in channel.send.call_args.args[0]
    finally:
        release.set()
        service.stop()


def test_bad_events_do_not_block_later_halt(tmp_path, caplog):
    channel = Mock()
    service = pump(tmp_path, channel)
    store = service.workflow.store
    store.audit("daily_review_generated", notes=SECRET)
    store.audit("live_safety_checked", error_count=SECRET)
    HaltGuard(store).halt("operator", SECRET)
    service.poll()
    service.poll()
    assert channel.send.call_count == 1
    assert "Trading halted" in channel.send.call_args.args[0]
    assert caplog.text.count("Skipped malformed") == 2
    assert SECRET not in caplog.text


def test_background_delivery_can_restart(tmp_path):
    from threading import Event

    channel = Mock()
    service = pump(tmp_path, channel)
    sent = Event()
    channel.send.side_effect = lambda text: sent.set()
    for count in [1, 2]:
        sent.clear()
        service.workflow.store.audit("live_safety_checked", error_count=count)
        service.start()
        try:
            assert sent.wait(timeout=3)
        finally:
            service.stop()
        assert not any(thread.is_alive() for thread in service.threads)
    assert channel.send.call_count == 2
