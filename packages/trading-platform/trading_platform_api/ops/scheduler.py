"""Queue recurring New York session tasks from --schedule or --tick.

Only the current monitor interval is due. Durable per-date task IDs let a
restarted scheduler or a competing tick skip already claimed work.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from ..data.market_calendar import close_hour, first_session, is_trading_day
from ..core.models import Agent, AgentRole, AgentTask
from ..core.store import Repository
from .automation import schedule_level, permits

NEW_YORK = ZoneInfo("America/New_York")
SCHEDULER_AGENT_NAME = "scheduler"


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
    post_close: time | None = None  # Default follows the session close.
    analysts: tuple[str, ...] | None = None
    universe: tuple[str, ...] = ()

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
        post_close = os.getenv("TRADING_PLATFORM_POST_CLOSE_TIME")
        return cls(
            watchlist=watchlist,
            universe=tuple(
                s.strip().upper()
                for s in os.getenv("TRADING_PLATFORM_DISCOVERY_UNIVERSE", "").split(",")
                if s.strip()
            ),
            analysts=analysts or None,
            pre_open=time.fromisoformat(
                os.getenv("TRADING_PLATFORM_PRE_OPEN_TIME", "09:00")
            ),
            post_close=time.fromisoformat(post_close) if post_close else None,
        )

    def jobs(self, local: datetime) -> list[ScheduledJob]:
        day = local.date()
        if day.weekday() == 5:
            return [ScheduledJob("retrospective", time(10), "retro.weekly")]
        if not is_trading_day(day):
            return []
        close = time(close_hour(day))
        settle = self.post_close or time(close.hour, 30)
        jobs = []
        if first_session(day):
            jobs.append(
                ScheduledJob("credit_tiers", time(8, 30), "credit.review_tiers")
            )
        if local.time() < close:
            jobs.extend(self._prepare(close))
        if local.time() < close:
            jobs.append(
                ScheduledJob(
                    "discovery",
                    min(self.pre_open, time(8, 45)),
                    "discovery.run",
                    {
                        "watchlist": list(self.watchlist),
                        "universe": list(self.universe),
                    },
                    until=close,
                )
            )
        if self.watchlist or self.universe or local.time() < close:
            payload = {"discovery": True}
            if self.analysts:
                payload["analysts"] = list(self.analysts)
            jobs.append(
                ScheduledJob(
                    "pre_open_cycle",
                    self.pre_open,
                    "pipeline.run_cycle",
                    payload,
                    until=close,
                )
            )
        if local.time() < close:
            jobs.append(
                ScheduledJob(
                    "execute", time(9, 35), "execution.submit_approved", until=close
                )
            )
        if time(9, 45) <= local.time() < time(close.hour, 15):
            jobs.extend(_monitor(local))
        jobs.extend(self._settle(settle, day))
        return jobs

    def _prepare(self, close):
        at = time(8, 30)
        jobs = [
            ScheduledJob("prepare.liveness", at, "worker.liveness", until=close),
            ScheduledJob("prepare.safety", at, "live.safety_check", until=close),
        ]
        for symbol in dict.fromkeys(self.watchlist):
            jobs.append(
                ScheduledJob(
                    f"prepare.quality.{symbol}",
                    at,
                    "market_data.quality_check",
                    {"symbol": symbol},
                    until=close,
                )
            )
        if self.watchlist:
            jobs.append(
                ScheduledJob(
                    "prepare.approvals",
                    at,
                    "broker.decline_stale_approvals",
                    until=close,
                )
            )
        return jobs

    def _settle(self, at, day):
        jobs = []
        jobs.append(
            ScheduledJob(
                "screen_bars",
                at,
                "market_data.ingest_bars",
                {
                    "symbols": sorted(set(self.universe + self.watchlist)),
                    "lookback_days": 410,
                    "end": day.isoformat(),
                },
            )
        )
        if self.watchlist:
            for source in ("news", "fundamentals", "relations"):
                name = f"ingest_{source}"
                jobs.append(
                    ScheduledJob(
                        name,
                        at,
                        f"market_data.{name}",
                        {"symbols": list(self.watchlist)},
                    )
                )
        jobs.extend(
            [
                ScheduledJob(
                    "realized_results",
                    at,
                    "broker.realized_results",
                    {"end": day.isoformat()},
                ),
                ScheduledJob("settle_decisions", at, "research.settle_decisions"),
                ScheduledJob("daily_review", at, "daily_review.generate"),
            ]
        )
        if self.universe:
            jobs.append(
                ScheduledJob(
                    "screen_feeds", at, "discovery.collect", {"day": day.isoformat()}
                )
            )
        return jobs


def _monitor(local: datetime):
    start = local.replace(minute=local.minute // 15 * 15, second=0, microsecond=0)
    end = start + timedelta(minutes=15)
    # sync_submitted already reconciles and syncs exits. Do not poll twice.
    return [
        ScheduledJob(
            f"monitor.{start:%H%M}.{kind}", start.time(), kind, until=end.time()
        )
        for kind in ("broker.sync_orders", "broker.audit_agent_orders", "triage.scan")
    ]


class Scheduler:
    def __init__(self, store: Repository, config: ScheduleConfig | None = None):
        self.store = store
        self.explicit = config is not None
        self.config = config or ScheduleConfig.from_env()
        self._day = None
        self._queued: set[str] = set()

    def agent_id(self) -> str:
        for agent in self.store.list_agents():
            if agent.name == SCHEDULER_AGENT_NAME:
                return agent.id
        agent = Agent(
            id="agent_scheduler", name=SCHEDULER_AGENT_NAME, role=AgentRole.MONITORING
        )
        if self.store.add_agent_once(agent):
            self.store.audit("agent_registered", agent_id=agent.id, role=agent.role)
        return agent.id

    def _jobs(self, local):
        from dataclasses import replace
        from ..strategies.registry import registry, LLM
        from ..strategies.batch import due

        entries = registry(self.store).entries
        research = entries[LLM]
        config = self.config
        if not self.explicit:
            config = replace(
                config,
                watchlist=tuple(research.universe),
                analysts=tuple(research.analysts),
            )
        active = any(
            due(e, local.date()) for e in entries.values() if not e.candidate_source
        )
        return [
            job
            for job in config.jobs(local)
            if active or job.name not in ("pre_open_cycle", "discovery")
        ]

    def tick(self, now: datetime | None = None) -> list[AgentTask]:
        """Queue every job whose time has passed today and that has not been queued today."""
        local = (now or datetime.now(NEW_YORK)).astimezone(NEW_YORK)
        level = schedule_level(self.store)
        jobs = [job for job in self._jobs(local) if permits(level, job.name)]
        if not jobs:
            return []
        day = local.date().isoformat()
        agent_id = self.agent_id()
        if day != self._day:
            # Honor pre-upgrade tasks with random IDs. Avoid a history scan on every poll.
            self._queued = self.store.scheduled_jobs(agent_id, day)
            self._day = day
        created = []
        for job in jobs:
            if local.time() < job.at or job.name in self._queued:
                continue
            if job.until and local.time() >= job.until:
                self.store.audit(
                    "schedule_job_skipped",
                    job=job.name,
                    date=day,
                    reason="past session window",
                )
            elif task := self._queue(job, day, agent_id):
                created.append(task)
            self._queued.add(job.name)
        return created

    def _queue(self, job, day, agent_id):
        payload = {**job.payload, "schedule_job": job.name, "schedule_date": day}
        if job.until:
            payload["schedule_until"] = f"{day}T{job.until.isoformat()}"
        if job.kind == "pipeline.run_cycle":
            payload["trade_date"] = day
        if job.kind == "daily_review.generate":
            payload["report_date"] = day
        slot = uuid5(NAMESPACE_URL, f"schedule/{day}/{job.name}")
        task = AgentTask(
            id=f"task_{slot.hex}", agent_id=agent_id, kind=job.kind, payload=payload
        )
        if not self.store.add_task_once(task):
            return None
        self.store.audit(
            "agent_task_created", task_id=task.id, agent_id=agent_id, kind=task.kind
        )
        self.store.audit(
            "schedule_task_queued",
            task_id=task.id,
            kind=task.kind,
            job=job.name,
            date=day,
        )
        return task
