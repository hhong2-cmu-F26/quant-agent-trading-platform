from __future__ import annotations

import argparse
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..broker.factory import build_broker_gateway_from_env
from ..trading.execution_policy import ExecutionPolicy, ExecutionPolicyConfig
from ..trading.orders import OrderWorkflow
from ..core.env import env_flag
from ..core.paths import default_data_dir
from ..trading.risk import PortfolioRiskEngine
from .liveness import WorkerLiveness
from .notifications import Notifications
from .scheduler import Scheduler
from ..core.sqlite_store import SQLiteStore
from ..core.store import Repository
from .worker import AgentTaskWorker, TaskRunSummary, build_default_worker

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WorkerServiceConfig:
    poll_interval_seconds: float = 2.0
    batch_size: int = 10
    max_iterations: int | None = None
    idle_sleep: bool = True
    schedule: bool = False


@dataclass
class WorkerServiceStats:
    iterations: int = 0
    processed: int = 0
    succeeded: int = 0
    failed: int = 0
    batches: list[TaskRunSummary] = field(default_factory=list)


class WorkerService:
    """Polls durable agent tasks with a reusable worker instance."""

    def __init__(
        self,
        worker: AgentTaskWorker,
        config: WorkerServiceConfig | None = None,
        scheduler: Scheduler | None = None,
        notifications: Notifications | None = None,
    ):
        self.worker = worker
        self.config = config or WorkerServiceConfig()
        self.scheduler = (
            scheduler
            if scheduler is not None
            else (Scheduler(worker.store) if self.config.schedule else None)
        )
        self.notifications = notifications
        self.stop_requested = False

    def stop(self) -> None:
        self.stop_requested = True

    def run(self) -> WorkerServiceStats:
        if self.notifications is None:
            return self._poll()
        self.notifications.start()
        try:
            return self._poll()
        finally:
            self.notifications.stop()

    def _poll(self) -> WorkerServiceStats:
        stats = WorkerServiceStats()
        liveness = WorkerLiveness(self.worker.store)
        while not self.stop_requested:
            liveness.poll(getattr(self.worker, "reconcile_on_restart", None))
            if self.scheduler is not None:
                try:
                    self.scheduler.tick()
                except Exception:  # noqa: BLE001 - a scheduling error must not stop task processing
                    logger.exception(
                        "scheduler tick failed; queued tasks are still processed"
                    )
            summary = self.worker.run_once(limit=self.config.batch_size)
            stats.iterations += 1
            stats.processed += summary.processed
            stats.succeeded += summary.succeeded
            stats.failed += summary.failed
            stats.batches.append(summary)

            if (
                self.config.max_iterations is not None
                and stats.iterations >= self.config.max_iterations
            ):
                break
            if (
                summary.processed == 0
                and self.config.idle_sleep
                and self.config.poll_interval_seconds > 0
            ):
                time.sleep(self.config.poll_interval_seconds)
        return stats


def build_worker_from_repository(repository: Repository) -> AgentTaskWorker:
    return build_default_worker(repository, _workflow(repository))


def _workflow(repository):
    return OrderWorkflow(
        repository,
        PortfolioRiskEngine(repository),
        build_broker_gateway_from_env(repository),
        ExecutionPolicy(ExecutionPolicyConfig.from_env()),
    )


def default_db_path() -> Path:
    return default_data_dir() / "trading_platform.db"


def build_service_from_env(config: WorkerServiceConfig) -> WorkerService:
    db_path = os.getenv("TRADING_PLATFORM_DB_PATH", str(default_db_path()))
    repository = SQLiteStore(db_path)
    workflow = _workflow(repository)
    try:
        notifications = Notifications.from_env(workflow)
    except Exception:  # Invalid transport settings must not stop broker monitoring.
        logger.error(
            "Operator notifications disabled. Check email and dashboard settings."
        )
        notifications = None
    return WorkerService(
        build_default_worker(repository, workflow), config, notifications=notifications
    )


def tick_from_env() -> int:
    """Queue the due scheduled jobs once and exit; processing is left to the worker."""
    repository = SQLiteStore(
        os.getenv("TRADING_PLATFORM_DB_PATH", str(default_db_path()))
    )
    queued = Scheduler(repository).tick()
    for task in queued:
        print(f"queued {task.payload['schedule_job']} ({task.kind}) {task.id}")
    print(f"scheduler tick queued={len(queued)}")
    return 0


def configure_logging() -> None:
    """Log to ``TRADING_PLATFORM_WORKER_LOG`` when set; the triage agent reads its tail."""
    path = os.getenv("TRADING_PLATFORM_WORKER_LOG")
    if path:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        logging.basicConfig(
            filename=path,
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the quant agent task worker.")
    parser.add_argument("--batch-size", type=int, default=10)
    parser.add_argument("--poll-interval", type=float, default=2.0)
    parser.add_argument("--max-iterations", type=int, default=None)
    parser.add_argument(
        "--schedule",
        action="store_true",
        help="queue session monitoring, watchlist research, settlement and periodic reviews",
    )
    parser.add_argument(
        "--tick",
        action="store_true",
        help="queue the jobs that are due now and exit, for cron or Task Scheduler",
    )
    args = parser.parse_args(argv)
    configure_logging()

    if args.tick:
        return tick_from_env()

    service = build_service_from_env(
        WorkerServiceConfig(
            batch_size=args.batch_size,
            poll_interval_seconds=args.poll_interval,
            max_iterations=args.max_iterations,
            schedule=args.schedule
            or env_flag("TRADING_PLATFORM_SCHEDULE_ENABLED", False),
        )
    )
    stats = service.run()
    print(
        "worker stopped "
        f"iterations={stats.iterations} processed={stats.processed} "
        f"succeeded={stats.succeeded} failed={stats.failed}"
    )
    return 0 if stats.failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
