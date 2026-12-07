"""Queue the trading day's recurring tasks at fixed New York times.

Each job runs at most once per trading day: before queueing, the scheduler
looks for a task it already queued for that job and date. Weekends and NYSE
holidays are skipped (``data/market_calendar.py``).

The worker can tick the scheduler on every poll (``--schedule``), or an outside
scheduler such as cron or Windows Task Scheduler can run
``python -m trading_platform_api.ops.worker_service --tick`` every few minutes: it
queues the due jobs and exits, and a separately running worker processes them.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, time
from zoneinfo import ZoneInfo

from .agent_os import AgentOS
from ..data.market_calendar import is_trading_day
from ..core.models import Agent, AgentRole, AgentTask
from ..core.store import Repository

NEW_YORK = ZoneInfo("America/New_York")
SCHEDULER_AGENT_NAME = "scheduler"
MARKET_CLOSE = time(16, 0)


@dataclass(frozen=True)
class ScheduledJob:
    name: str
    at: time  # New York wall-clock time
    kind: str
    payload: dict = field(default_factory=dict)
    # Not queued at or after this New York time: a job whose moment has passed (a pre-open
    # cycle when the worker starts after the close) is skipped for the day, not run late.
    until: time | None = None


@dataclass(frozen=True)
class ScheduleConfig:
    watchlist: tuple[str, ...] = ()
    pre_open: time = time(9, 0)
    post_close: time = time(16, 30)
    analysts: tuple[str, ...] | None = None

    @classmethod
    def from_env(cls) -> "ScheduleConfig":
        watchlist = tuple(
            s.strip().upper()
            for s in os.getenv("TRADING_PLATFORM_WATCHLIST", "").split(",")
            if s.strip()
        )
        analysts = tuple(
            a.strip()
            for a in os.getenv("TRADING_PLATFORM_ANALYSTS", "").split(",")
            if a.strip()
        )
        return cls(
            watchlist=watchlist,
            analysts=analysts or None,
            pre_open=time.fromisoformat(
                os.getenv("TRADING_PLATFORM_PRE_OPEN_TIME", "09:00")
            ),
            post_close=time.fromisoformat(
                os.getenv("TRADING_PLATFORM_POST_CLOSE_TIME", "16:30")
            ),
        )

    def jobs(self) -> list[ScheduledJob]:
        jobs = []
        if self.watchlist:
            payload: dict = {"watchlist": list(self.watchlist)}
            if self.analysts:
                payload["analysts"] = list(self.analysts)
            jobs.append(
                ScheduledJob(
                    "pre_open_cycle",
                    self.pre_open,
                    "pipeline.run_cycle",
                    payload,
                    until=MARKET_CLOSE,
                )
            )
        if self.watchlist:
            # Build the news and fundamentals history later replays read point-in-time.
            symbols = {"symbols": list(self.watchlist)}
            jobs.append(
                ScheduledJob(
                    "ingest_news", self.post_close, "market_data.ingest_news", symbols
                )
            )
            jobs.append(
                ScheduledJob(
                    "ingest_fundamentals",
                    self.post_close,
                    "market_data.ingest_fundamentals",
                    symbols,
                )
            )
            jobs.append(
                ScheduledJob(
                    "ingest_relations",
                    self.post_close,
                    "market_data.ingest_relations",
                    symbols,
                )
            )
        jobs.append(
            ScheduledJob(
                "settle_decisions", self.post_close, "research.settle_decisions"
            )
        )
        jobs.append(
            ScheduledJob("daily_review", self.post_close, "daily_review.generate")
        )
        return jobs


class Scheduler:
    def __init__(self, store: Repository, config: ScheduleConfig | None = None):
        self.store = store
        self.config = config or ScheduleConfig.from_env()
        self.agent_os = AgentOS(store)
        self._skipped: set[tuple[str, str]] = set()

    def agent_id(self) -> str:
        for agent in self.store.list_agents():
            if agent.name == SCHEDULER_AGENT_NAME:
                return agent.id
        return self.agent_os.register_agent(
            Agent(name=SCHEDULER_AGENT_NAME, role=AgentRole.MONITORING)
        ).id

    def tick(self, now: datetime | None = None) -> list[AgentTask]:
        """Queue every job whose time has passed today and that has not been queued today."""
        local = (now or datetime.now(NEW_YORK)).astimezone(NEW_YORK)
        if not is_trading_day(local.date()):
            return []
        day = local.date().isoformat()
        agent_id = self.agent_id()
        queued_today = {
            task.payload.get("schedule_job")
            for task in self.store.list_tasks_for_agent(agent_id, limit=100_000)
            if task.payload.get("schedule_date") == day
        }
        created = []
        for job in self.config.jobs():
            if local.time() < job.at or job.name in queued_today:
                continue
            if job.until is not None and local.time() >= job.until:
                if (job.name, day) not in self._skipped:
                    self._skipped.add((job.name, day))
                    self.store.audit(
                        "schedule_job_skipped",
                        job=job.name,
                        date=day,
                        reason=f"past {job.until.isoformat('minutes')} New York time",
                    )
                continue
            payload = {**job.payload, "schedule_job": job.name, "schedule_date": day}
            if job.kind == "pipeline.run_cycle":
                payload["trade_date"] = day
            if job.kind == "daily_review.generate":
                payload["report_date"] = day
            created.append(
                self.agent_os.create_task(
                    AgentTask(agent_id=agent_id, kind=job.kind, payload=payload)
                )
            )
        for task in created:
            self.store.audit(
                "schedule_task_queued",
                task_id=task.id,
                kind=task.kind,
                job=task.payload["schedule_job"],
                date=day,
            )
        return created
