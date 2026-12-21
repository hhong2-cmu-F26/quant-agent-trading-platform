from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import asyncio
import logging
import os
from datetime import datetime, timedelta

from ..strategies.backtest import (
    momentum_backtest_config,
    MomentumBacktestEngine,
    backtest_record_from_result,
)
from ..trading.order_sync import BrokerOrderSyncService
from ..data.documents import DocumentIngestionService, DocumentSources
from ..data.ingestion import BarIngestionService
from .daily_review import DailyReviewService
from .liveness import worker_status
from ..trading.live_safety import LiveSafetyConfig, LiveSafetyService
from ..core.market_data import DataQualityChecker, FeatureEngine, PriceBar
from ..core.models import (
    AgentTask,
    ObservationRecord,
    ObservationStatus,
    StrategyParameterChange,
    utc_now,
)
from .observations import ObservationService
from ..trading.orders import OrderWorkflow
from ..strategies.parameter_governance import ParameterGovernanceService
from ..trading.portfolio_sync import PortfolioSyncService
from ..strategies.scoring import StrategyScorer, StrategyScoringConfig
from ..core.store import Repository

if TYPE_CHECKING:
    from ..research.bridge.service import ResearchBridgeService
    from .cycle import PipelineService
    from ..research.service import ResearchService
    from ..assistants.triage.agent import TriageAgent
from ..strategies.momentum import MomentumStrategy, MomentumStrategyConfig

logger = logging.getLogger(__name__)

TaskHandler = Callable[[AgentTask], dict[str, Any]]


def sec_statements():
    """Quarterly statements as filed (SEC EDGAR) for fundamentals snapshots; None when disabled."""
    disabled = {
        v.strip().lower()
        for v in os.getenv("TRADING_PLATFORM_DISABLED_VENDORS", "").split(",")
    }
    if "sec_edgar" in disabled:
        return None
    from ..data.vendors import sec_edgar

    def fetch(symbol: str) -> dict[str, str]:
        out = {}
        for kind in ("balance_sheet", "income_statement", "cashflow"):
            try:
                out[kind] = getattr(sec_edgar, f"get_{kind}")(symbol, "quarterly", None)
            except Exception:  # noqa: BLE001 - not every symbol files with the SEC
                continue
        return out

    return fetch


def robinhood_politician_trades():
    """Disclosed politician trades from Robinhood; None when it is disabled or not signed in.

    The Robinhood transport is built on the first call, so news and fundamentals
    ingestion, which share the document service, never depend on it.
    """
    disabled = {
        v.strip().lower()
        for v in os.getenv("TRADING_PLATFORM_DISABLED_VENDORS", "").split(",")
    }
    if "robinhood" in disabled:
        return None
    from ..broker.factory import robinhood_credentials_available

    if not robinhood_credentials_available():
        return None
    vendor: list[Any] = []

    def fetch(symbol: str) -> list[dict[str, Any]]:
        if not vendor:
            from ..data.vendors.robinhood import RobinhoodResearchVendor

            vendor.append(RobinhoodResearchVendor.from_env())
        return vendor[0].politician_trade_rows(symbol)

    return fetch


@dataclass
class TaskRunSummary:
    processed: int
    succeeded: int
    failed: int


class AgentTaskWorker:
    """Synchronous task worker for agent OS jobs.

    This is intentionally small and deterministic. A real deployment can run
    this loop from a separate process while keeping the same handler contract.
    """

    def __init__(self, store: Repository):
        self.store = store
        self.before_execute: Callable[[], None] | None = None
        self.handlers: dict[str, TaskHandler] = {}
        self.reconcile_on_restart: Callable[[], dict] | None = None
        # Runs after each batch that processed a task (the triage scan); errors are logged.
        self.after_batch: Callable[[TaskRunSummary], None] | None = None

    def register(self, kind: str, handler: TaskHandler) -> None:
        self.handlers[kind] = handler

    def register_all(self, routes: dict[str, TaskHandler]) -> None:
        for kind, handler in routes.items():
            self.register(kind, handler)

    def run_once(self, limit: int = 10) -> TaskRunSummary:
        # Recheck before each cycle, including one-off API batches. A blocked
        # cycle must not starve later monitoring or protective work.
        pending = self.store.list_tasks(status="pending", limit=None)
        processed = succeeded = 0
        for task in pending:
            if processed >= limit:
                break
            if (
                task.kind in {"pipeline.run_cycle", "discovery.run"}
                and worker_status(self.store)["cycles_blocked"]
            ):
                continue
            succeeded += self._run(task)
            processed += 1
        summary = TaskRunSummary(
            processed=processed, succeeded=succeeded, failed=processed - succeeded
        )
        if processed and self.after_batch is not None:
            try:
                self.after_batch(summary)
            except Exception:  # noqa: BLE001 - a hook must not stop the worker
                logger.exception("after-batch hook failed")
        return summary

    def _dispatch(self, task, handler):
        from .scheduler import NEW_YORK

        from .automation import schedule_level, permits

        job = task.payload.get("schedule_job")
        if job == "execute" and self.before_execute:
            self.before_execute()
        if job and not permits(schedule_level(self.store), job):
            self.store.audit(
                "schedule_job_skipped",
                task_id=task.id,
                job=job,
                reason="automation level",
            )
            return {"skipped": "automation level"}
        until = task.payload.get("schedule_until")
        if not until and task.payload.get("schedule_job") == "pre_open_cycle":
            # Older scheduled cycles had a trade date but no explicit deadline.
            from ..data.market_calendar import close_hour

            day = datetime.fromisoformat(task.payload["schedule_date"]).date()
            until = f"{day.isoformat()}T{close_hour(day):02d}:00:00"
        if until:
            deadline = datetime.fromisoformat(until).replace(tzinfo=NEW_YORK)
            if task.started_at >= deadline:
                self.store.audit(
                    "schedule_job_skipped",
                    task_id=task.id,
                    job=task.payload["schedule_job"],
                    reason="expired in queue",
                )
                return {"skipped": "expired in queue"}
        return handler(task)

    def _run(self, task: AgentTask) -> bool:
        """Run one task through its handler and save the outcome; True when it succeeded."""
        handler = self.handlers.get(task.kind)
        task.status = "running"
        task.started_at = utc_now()
        self.store.save_task(task)
        try:
            if handler is None:
                raise ValueError(f"no handler registered for task kind: {task.kind}")
            task.result = self._dispatch(task, handler)
            task.status = "completed"
            task.completed_at = utc_now()
            task.error = None
            self.store.audit("agent_task_completed", task_id=task.id, kind=task.kind)
            return True
        except Exception as exc:
            task.status = "failed"
            task.completed_at = utc_now()
            task.error = str(exc)
            logger.warning("task %s (%s) failed: %s", task.id, task.kind, exc)
            self.store.audit(
                "agent_task_failed",
                task_id=task.id,
                kind=task.kind,
                error=task.error,
            )
            return False
        finally:
            self.store.save_task(task)


class QuantTaskHandlers:
    def __init__(self, workflow: OrderWorkflow):
        self.workflow = workflow
        self.feature_engine = FeatureEngine()

    def momentum_proposal(self, task: AgentTask) -> dict[str, Any]:
        bars_payload = task.payload.get("bars")
        lookback = int(task.payload.get("lookback", 20))
        if isinstance(bars_payload, list):
            bars = [PriceBar.model_validate(item) for item in bars_payload]
        else:
            symbol = str(task.payload.get("symbol") or "").strip()
            if not symbol:
                raise ValueError("payload.bars or payload.symbol is required")
            as_of = task.payload.get("as_of")
            bars = self.workflow.store.list_price_bars(
                symbol,
                limit=int(task.payload.get("limit", 200)),
                as_of=datetime.fromisoformat(as_of) if as_of else None,
            )

        features = self.feature_engine.build_snapshot(bars, lookback=lookback)
        strategy = MomentumStrategy(
            MomentumStrategyConfig(
                min_momentum=float(task.payload.get("min_momentum", 0.03)),
                max_volatility=float(task.payload.get("max_volatility", 0.60)),
                target_notional=float(task.payload.get("target_notional", 500.0)),
            )
        )
        proposal_request = strategy.propose(task.agent_id, features)
        if proposal_request is None:
            return {
                "proposal_created": False,
                "reason": "strategy conditions not met",
                "features": features.model_dump(mode="json"),
            }

        from ..strategies.registry import registry, LONG
        from ..strategies.batch import Intent, observe

        spec = registry(self.workflow.store).entries[LONG]
        if spec.mode in ("off", "shadow"):
            if spec.mode == "shadow":
                observe(
                    self.workflow.store,
                    Intent(spec, proposal_request),
                    bars[-1].timestamp.date().isoformat(),
                )
            return {"proposal_created": False, "reason": spec.mode}
        proposal = self.workflow.create_proposal(proposal_request)
        return {
            "proposal_created": True,
            "proposal_id": proposal.id,
            "features": features.model_dump(mode="json"),
        }


class MarketDataTaskHandlers:
    def __init__(
        self,
        store: Repository,
        workflow: OrderWorkflow,
        ingestion: BarIngestionService | None = None,
        documents: DocumentIngestionService | None = None,
    ):
        self.store = store
        self.workflow = workflow
        self.quality_checker = DataQualityChecker()
        self.ingestion = ingestion or BarIngestionService(store)
        self._documents = documents

    def ingest_bars(self, task: AgentTask) -> dict[str, Any]:
        if task.payload.get("schedule_job") == "screen_bars":
            symbols = set(task.payload["symbols"])
            for report in self.store.loop_reports("discovery")[:6]:
                symbols.update(r["symbol"] for r in report.data["candidates"])
            if not symbols:
                return {"skipped": "no candidates"}
            symbols = sorted(symbols | {"SPY"})
        else:
            symbols = self._symbols(task)
        return self.ingestion.ingest(
            symbols,
            start=task.payload.get("start"),
            end=task.payload.get("end"),
            lookback_days=int(task.payload.get("lookback_days", 365)),
        )

    def documents(self) -> DocumentIngestionService:
        if self._documents is None:
            self._documents = DocumentIngestionService(
                self.store,
                DocumentSources(
                    statements=sec_statements(),
                    politician_trades=robinhood_politician_trades(),
                ),
            )
        return self._documents

    def collect_screen(self, task):
        from ..data.discovery_feeds import collect

        return collect(self.documents(), task.payload["day"])

    def ingest_news(self, task: AgentTask) -> dict[str, Any]:
        return {
            "results": [
                self.documents().ingest_news(symbol) for symbol in self._symbols(task)
            ]
        }

    def ingest_fundamentals(self, task: AgentTask) -> dict[str, Any]:
        return {
            "results": [
                self.documents().ingest_fundamentals(symbol)
                for symbol in self._symbols(task)
            ]
        }

    def ingest_relations(self, task: AgentTask) -> dict[str, Any]:
        """Holders and politician trades, the entity graph's inputs beyond news and fundamentals."""
        documents = self.documents()

        def attempt(ingest, symbol: str) -> dict[str, Any]:
            # one symbol or source failing shouldn't drop the rest
            try:
                return ingest(symbol)
            except Exception as exc:  # noqa: BLE001
                return {"symbol": symbol, "error": f"{type(exc).__name__}: {exc}"}

        results = [
            {
                "holders": attempt(documents.ingest_holders, symbol),
                "politician_trades": attempt(
                    documents.ingest_politician_trades, symbol
                ),
            }
            for symbol in self._symbols(task)
        ]
        errors = [
            r[source]["error"]
            for r in results
            for source in ("holders", "politician_trades")
            if "error" in r[source]
        ]
        if errors and len(errors) == 2 * len(results):
            raise RuntimeError(f"every relation ingestion failed: {errors[0]}")
        return {"results": results}

    def quality_check(self, task: AgentTask) -> dict[str, Any]:
        symbol = str(task.payload.get("symbol") or "").strip()
        if not symbol:
            raise ValueError("payload.symbol is required")
        limit = int(task.payload.get("limit", 200))
        max_staleness_seconds = task.payload.get("max_staleness_seconds")
        max_staleness = (
            timedelta(seconds=int(max_staleness_seconds))
            if max_staleness_seconds is not None
            else None
        )
        bars = self.store.list_price_bars(symbol, limit=limit)
        report = self.quality_checker.check(
            bars,
            expected_symbol=symbol,
            max_staleness=max_staleness,
        )
        return report.model_dump(mode="json")

    def quote_snapshot(self, task: AgentTask) -> dict[str, Any]:
        symbols = self._symbols(task)
        quotes = asyncio.run(self.workflow.broker.get_equity_quotes(symbols))
        self.store.audit(
            "broker_quotes_checked",
            symbols=[quote.symbol for quote in quotes],
            quote_count=len(quotes),
        )
        return {
            "quote_count": len(quotes),
            "quotes": [quote.model_dump(mode="json") for quote in quotes],
        }

    def tradability_check(self, task: AgentTask) -> dict[str, Any]:
        symbols = self._symbols(task)
        results = asyncio.run(self.workflow.broker.get_equity_tradability(symbols))
        self.store.audit(
            "broker_tradability_checked",
            symbols=[result.symbol for result in results],
            blocked=[result.symbol for result in results if result.state != "tradable"],
        )
        return {
            "tradability_count": len(results),
            "tradability": [result.model_dump(mode="json") for result in results],
        }

    def _symbols(self, task: AgentTask) -> list[str]:
        payload_symbols = task.payload.get("symbols")
        if isinstance(payload_symbols, list):
            symbols = [
                str(symbol).strip().upper()
                for symbol in payload_symbols
                if str(symbol).strip()
            ]
        else:
            symbol = str(task.payload.get("symbol") or "").strip().upper()
            symbols = [symbol] if symbol else []
        if not symbols:
            raise ValueError("payload.symbols or payload.symbol is required")
        return symbols


class BacktestTaskHandlers:
    def __init__(self, store: Repository):
        self.store = store

    def momentum(self, task: AgentTask) -> dict[str, Any]:
        bars_payload = task.payload.get("bars")
        if isinstance(bars_payload, list):
            bars = [PriceBar.model_validate(item) for item in bars_payload]
        else:
            symbol = str(task.payload.get("symbol") or "").strip()
            if not symbol:
                raise ValueError("payload.bars or payload.symbol is required")
            bars = self.store.list_price_bars(
                symbol, limit=int(task.payload.get("limit", 500))
            )

        engine = MomentumBacktestEngine(momentum_backtest_config(task.payload))
        result = engine.run(bars)
        record = self.store.save_backtest(
            backtest_record_from_result(result, engine.config)
        )
        self.store.audit(
            "backtest_recorded",
            backtest_id=record.id,
            symbol=record.symbol,
            strategy_id=record.strategy_id,
        )
        return {
            "backtest_id": record.id,
            "record": record.model_dump(mode="json"),
            "result": result.model_dump(mode="json"),
        }


class StrategyScoringTaskHandlers:
    def __init__(self, store: Repository):
        self.store = store

    def score_backtests(self, task: AgentTask) -> dict[str, Any]:
        symbol = task.payload.get("symbol")
        symbol_filter = str(symbol).strip() if symbol is not None else None
        records = self.store.list_backtests(
            symbol=symbol_filter or None,
            limit=int(task.payload.get("limit", 50)),
        )
        scorer = StrategyScorer(
            StrategyScoringConfig(
                min_trades=int(task.payload.get("min_trades", 1)),
                drawdown_weight=float(task.payload.get("drawdown_weight", 1.0)),
                rejected_trade_penalty=float(
                    task.payload.get("rejected_trade_penalty", 2.0)
                ),
                low_trade_penalty=float(task.payload.get("low_trade_penalty", 5.0)),
                out_of_sample_weight=float(
                    task.payload.get("out_of_sample_weight", 0.25)
                ),
                train_holdout_gap_penalty=float(
                    task.payload.get("train_holdout_gap_penalty", 0.5)
                ),
            )
        )
        from ..broker.results import latest_realized
        from ..strategies.scoring import attach_realized

        scores = attach_realized(scorer.score(records), latest_realized(self.store))
        return {
            "score_count": len(scores),
            "scores": [score.model_dump(mode="json") for score in scores],
        }


class PortfolioTaskHandlers:
    def __init__(self, workflow: OrderWorkflow):
        self.sync_service = PortfolioSyncService(workflow.store, workflow.broker)

    def sync(self, task: AgentTask) -> dict[str, Any]:
        result = asyncio.run(self.sync_service.sync())
        return {
            "account": result["account"].model_dump(mode="json"),
            "positions": [
                position.model_dump(mode="json") for position in result["positions"]
            ],
            "position_count": result["position_count"],
        }


class ScheduledReviews:
    """Report manual approvals and reconcile Portfolio Manager tiers."""

    def __init__(self, store: Repository):
        self.store = store

    def approved(self, task: AgentTask) -> dict:
        from ..broker.halt import HaltGuard
        from ..core.models import ProposalStatus

        proposals = self.store.list_proposals(
            status=ProposalStatus.APPROVED_FOR_EXECUTION.value, limit=None
        )
        return {
            "mode": "propose",
            "halt": HaltGuard(self.store).status(),
            "awaiting_manual_submission": [p.id for p in proposals],
        }

    def tiers(self, task: AgentTask) -> dict:
        from ..research.credit.ledger import CreditConfig, leaderboard
        from ..research.credit.tiers import PORTFOLIO_MANAGER, tier_in_force
        from ..research.parameters import active_research_parameters

        params, _ = active_research_parameters(self.store)
        from ..research.credit.tiers import sync_tiers

        config = CreditConfig.from_params(params)
        # A queued task cannot choose a historical date to override current tiers.
        sync_tiers(self.store, config)
        rows = leaderboard(self.store, "decisions", None, config)
        return {
            "tiers": [
                {
                    "key": row["key"],
                    "current": tier_in_force(self.store, row["key"]),
                    "computed": row["tier"],
                    "interval": row["interval"],
                    "reliability": row["reliability"],
                }
                for row in rows
                if row["role"] == PORTFOLIO_MANAGER
            ]
        }


class BrokerTaskHandlers:
    def __init__(self, workflow: OrderWorkflow):
        self.workflow = workflow
        self.order_sync = BrokerOrderSyncService(workflow.store, workflow.broker)

    def submit_approved(self, task: AgentTask) -> dict:
        from ..trading.automatic import submit_approved

        return asyncio.run(submit_approved(self.workflow))

    def reconcile_submitted(self, task: AgentTask) -> dict[str, Any]:
        limit = int(task.payload.get("limit", 50))
        from .automation import current, sample

        result = asyncio.run(self.order_sync.sync_submitted(limit=limit))
        if current(self.workflow.store).level == "auto":
            asyncio.run(sample(self.workflow))
        return result


class BrokerOversightTaskHandlers:
    """Broker-held exits, pending approvals and broker-realized results."""

    def __init__(self, workflow: OrderWorkflow):
        from ..broker.oversight import BrokerOversightService, OversightConfig
        from ..broker.results import RealizedResultsService

        self.workflow = workflow
        self.oversight = BrokerOversightService(
            workflow.store, workflow.broker, OversightConfig.from_env()
        )
        self.results = RealizedResultsService(workflow.store, workflow.broker)

    def place_exits(self, task: AgentTask) -> dict[str, Any]:
        return asyncio.run(
            self.workflow.protective.protect_filled(
                limit=int(task.payload.get("limit", 100))
            )
        )

    def sync_exits(self, task: AgentTask) -> dict[str, Any]:
        return asyncio.run(self.workflow.protective.sync())

    def decline_stale_approvals(self, task: AgentTask) -> dict[str, Any]:
        return asyncio.run(self.oversight.decline_stale())

    def audit_agent_orders(self, task: AgentTask) -> dict[str, Any]:
        unknown = asyncio.run(self.oversight.unknown_agent_orders())
        if unknown:
            from ..assistants.triage.incidents import IncidentService
            from ..broker.halt import HaltGuard
            from ..core.models import LiveSafetyReport
            from ..trading.live_safety import unknown_orders_issue

            store = self.workflow.store
            from .automation import trip

            HaltGuard(store).halt("broker.audit_agent_orders", "unknown_agent_orders")
            trip(store, "unknown_orders")
            IncidentService(store).record_safety(
                LiveSafetyReport(
                    passed=False, issue_count=1, issues=[unknown_orders_issue(unknown)]
                )
            )
        return {"supported": unknown is not None, "unknown": unknown or []}

    def realized_results(self, task: AgentTask) -> dict[str, Any]:
        from datetime import date, timedelta

        end = (
            date.fromisoformat(task.payload["end"])
            if task.payload.get("end")
            else date.today()
        )
        start = (
            date.fromisoformat(task.payload["start"])
            if task.payload.get("start")
            else end - timedelta(days=int(task.payload.get("days", 90)))
        )
        return asyncio.run(
            self.results.collect(
                start, end, span=str(task.payload.get("span", "3month"))
            )
        )


class ProtectionTaskHandlers:
    def __init__(self, workflow: OrderWorkflow):
        self.workflow = workflow

    def review(self, task: AgentTask) -> dict[str, Any]:
        proposal_id = str(task.payload.get("proposal_id") or "").strip()
        if not proposal_id:
            raise ValueError("payload.proposal_id is required")
        proposal = self.workflow.protection_review(proposal_id)
        return {
            "proposal_id": proposal.id,
            "protection": proposal.protection.model_dump(mode="json")
            if proposal.protection
            else None,
        }


class ObservationTaskHandlers:
    def __init__(self, store: Repository):
        self.service = ObservationService(store)

    def record(self, task: AgentTask) -> dict[str, Any]:
        record = self.service.record(ObservationRecord.model_validate(task.payload))
        return {"observation": record.model_dump(mode="json")}

    def update(self, task: AgentTask) -> dict[str, Any]:
        observation_id = str(task.payload.get("observation_id") or "").strip()
        if not observation_id:
            raise ValueError("payload.observation_id is required")
        follow_up = task.payload.get("follow_up") or {}
        if not isinstance(follow_up, dict):
            raise ValueError("payload.follow_up must be an object")
        status_value = task.payload.get("status")
        status = ObservationStatus(status_value) if status_value else None
        record = self.service.update_follow_up(observation_id, follow_up, status=status)
        return {"observation": record.model_dump(mode="json")}


class LiveSafetyTaskHandlers:
    def __init__(self, workflow: OrderWorkflow):
        self.workflow = workflow

    def check(self, task: AgentTask) -> dict[str, Any]:
        config = LiveSafetyConfig(
            max_pending_tasks=int(task.payload.get("max_pending_tasks", 100)),
            max_running_tasks=int(task.payload.get("max_running_tasks", 10)),
            max_market_data_age_seconds=int(
                task.payload.get("max_market_data_age_seconds", 86_400)
            ),
            max_submitted_order_age_seconds=int(
                task.payload.get("max_submitted_order_age_seconds", 3_600)
            ),
        )
        service = LiveSafetyService(self.workflow.store, self.workflow.broker, config)
        report = asyncio.run(service.check())
        from ..assistants.triage.incidents import IncidentService

        opened = IncidentService(self.workflow.store).record_safety(report)
        return {
            **report.model_dump(mode="json"),
            "incidents_opened": [i.id for i in opened],
        }


class DailyReviewTaskHandlers:
    def __init__(self, store: Repository):
        self.service = DailyReviewService(store)

    def generate(self, task: AgentTask) -> dict[str, Any]:
        from datetime import date

        report_date_value = task.payload.get("report_date")
        try:
            report_date = (
                date.fromisoformat(str(report_date_value))
                if report_date_value
                else None
            )
        except ValueError as exc:
            raise ValueError("payload.report_date must use YYYY-MM-DD format") from exc
        report = self.service.generate(
            report_date=report_date, notes=str(task.payload.get("notes") or "")
        )
        return {"report": report.model_dump(mode="json")}


class ResearchTaskHandlers:
    def __init__(self, research: "ResearchService", bridge: "ResearchBridgeService"):
        self.research = research
        self.bridge = bridge

    def weekly(self, task):
        from .retrospective import weekly

        return weekly(self.research, task, self.settle_decisions)

    def settle_decisions(self, task: AgentTask) -> dict[str, Any]:
        from .screen import settle

        settle(self.research.store, utc_now())
        if self.research.memory is None:
            raise ValueError("decision memory is disabled")
        settled = self.research.memory.settle_pending(task.payload.get("symbol"))
        from ..research.credit.ledger import CreditConfig, CreditService
        from ..research.parameters import active_research_parameters

        params: dict[str, Any] = {}
        try:
            params, _ = active_research_parameters(self.research.store)
            credit = CreditService.from_memory(
                self.research.store,
                self.research.memory,
                CreditConfig.from_params(params),
            ).post_pending()
        except Exception as exc:  # noqa: BLE001 - settlement is saved; credit retries next time
            credit = {"error": f"{type(exc).__name__}: {exc}"}
        tiers = None
        try:
            from ..research.credit.tiers import SIZE_MODE, sync_tiers

            config = CreditConfig.from_params(params)
            if config.mode == SIZE_MODE:
                tiers = sync_tiers(self.research.store, config)
        except Exception as exc:  # noqa: BLE001 - tiers sync again next time
            tiers = {"error": f"{type(exc).__name__}: {exc}"}
        golden = None
        try:
            from ..research.credit.prompts import records_shown

            if records_shown(params):
                from ..research.evals.golden import MiningPlan, mine_golden_cases

                # Costly losses become golden candidates for an operator to review.
                golden = mine_golden_cases(
                    self.research.store,
                    MiningPlan(selections=("costly_loss",), audit_empty=False),
                )["added"]
        except Exception as exc:  # noqa: BLE001 - mining retries next time
            golden = {"error": f"{type(exc).__name__}: {exc}"}
        return {
            "settled": len(settled),
            "credit_entries": credit,
            "golden_candidates": golden,
            "credit_tiers": tiers,
            "outcomes": [
                o.model_dump(mode="json", exclude={"reflection"}) for o in settled
            ],
        }

    def backtest(self, task: AgentTask) -> dict[str, Any]:
        from ..research.evals.backtest import (
            BacktestGrid,
            backtest_summary,
            run_research_backtest,
        )

        payload = task.payload
        symbols = payload.get("symbols") or payload.get("watchlist")
        if not isinstance(symbols, list) or not symbols:
            raise ValueError("payload.symbols must be a non-empty list of symbols")
        if not payload.get("start_date") or not payload.get("end_date"):
            raise ValueError(
                "payload.start_date and payload.end_date are required (YYYY-MM-DD)"
            )
        analysts = payload.get("analysts")
        record = run_research_backtest(
            self.research,
            BacktestGrid(
                [str(s) for s in symbols],
                str(payload["start_date"]),
                str(payload["end_date"]),
                every_n_days=int(payload.get("every_n_days") or 5),
                analysts=list(analysts) if analysts else None,
            ),
        )
        return backtest_summary(record)

    def mine_golden_cases(self, task: AgentTask) -> dict[str, Any]:
        from ..research.evals.golden import (
            DEFAULT_PER_SELECTION,
            DEFAULT_THRESHOLD,
            MiningPlan,
            mine_golden_cases,
        )

        payload = task.payload
        return mine_golden_cases(
            self.research.store,
            MiningPlan(
                threshold=float(payload.get("threshold", DEFAULT_THRESHOLD)),
                per_selection=int(payload.get("per_selection", DEFAULT_PER_SELECTION)),
            ),
        )

    def eval(self, task: AgentTask) -> dict[str, Any]:
        from ..research.evals.golden_eval import eval_summary, run_golden_eval

        payload = task.payload
        parameters = payload.get("parameters")
        if parameters is not None and not isinstance(parameters, dict):
            raise ValueError("payload.parameters must be an object")
        record = run_golden_eval(
            self.research,
            parameters=parameters,
            change_id=str(payload.get("change_id") or "").strip() or None,
            label=str(payload.get("label") or ""),
        )
        return {**eval_summary(record), "metrics": record.metrics}

    def propose(self, task: AgentTask) -> dict[str, Any]:
        run_id = str(task.payload.get("research_run_id") or "").strip()
        if not run_id:
            raise ValueError("payload.research_run_id is required")
        return self.bridge.propose(
            run_id, agent_id=task.payload.get("agent_id") or task.agent_id
        )

    def analyze(self, task: AgentTask) -> dict[str, Any]:
        symbol = str(task.payload.get("symbol") or "").strip()
        if not symbol:
            raise ValueError("payload.symbol is required")
        analysts = task.payload.get("analysts")
        from ..research.service import RunOptions

        run = self.research.analyze(
            symbol,
            task.payload.get("trade_date"),
            RunOptions(
                analysts=list(analysts) if analysts else None, agent_id=task.agent_id
            ),
        )
        return {
            "research_run_id": run.id,
            "symbol": run.symbol,
            "trade_date": run.trade_date,
            "rating": run.rating,
            "status": run.status.value,
        }


class TriageTaskHandlers:
    def __init__(self, store: Repository, agent: "TriageAgent"):
        self.store = store
        self.agent = agent

    def scan(self, task: AgentTask) -> dict[str, Any]:
        from ..assistants.triage.incidents import IncidentService

        opened = IncidentService(self.store).scan()
        return {"opened": [i.id for i in opened]}

    def diagnose(self, task: AgentTask) -> dict[str, Any]:
        incident_id = str(task.payload.get("incident_id") or "").strip()
        if not incident_id:
            raise ValueError("payload.incident_id is required")
        incident = self.agent.diagnose(incident_id)
        return {
            "incident_id": incident.id,
            "status": incident.status.value,
            "cause_category": (incident.diagnosis or {}).get("cause_category"),
            "evidence_gate_passed": (incident.evidence_gate or {}).get("passed"),
            "error": incident.diagnosis_error,
        }

    def eval(self, task: AgentTask) -> dict[str, Any]:
        from ..assistants.triage.evals import run_triage_eval

        record = run_triage_eval(self.agent, label=str(task.payload.get("label") or ""))
        return {"eval_id": record.id, "status": record.status.value, **record.metrics}


class PipelineTaskHandlers:
    def __init__(self, pipeline: "PipelineService"):
        self.pipeline = pipeline

    def discover(self, task):
        from .discovery import discover
        from .scheduler import ScheduleConfig, NEW_YORK

        if (
            task.payload.get("schedule_date")
            and task.payload["schedule_date"]
            != utc_now().astimezone(NEW_YORK).date().isoformat()
        ):
            return {"skipped": "outside session date"}
        from uuid import NAMESPACE_URL, uuid5

        config = ScheduleConfig.from_env()
        day = task.payload.get("schedule_date")
        slot = uuid5(NAMESPACE_URL, f"schedule/{day}/discovery")
        if day and task.id == f"task_{slot.hex}":
            config = ScheduleConfig(
                watchlist=tuple(task.payload["watchlist"]),
                universe=tuple(task.payload["universe"]),
            )
        return discover(self.pipeline.workflow, config, self.pipeline.ingestion)

    def _selected(self, task):
        from copy import copy
        from dataclasses import replace
        from .scheduler import NEW_YORK

        day = task.payload["trade_date"]
        if day != utc_now().astimezone(NEW_YORK).date().isoformat():
            return {"skipped": "outside session date"}
        report = next(
            (
                r
                for r in self.pipeline.store.loop_reports("discovery")
                if r.day.isoformat() == day
            ),
            None,
        )
        if not report:
            raise ValueError("no discovery list for the scheduled session")
        if not report.data["selected"]:
            from ..strategies.batch import due
            from ..strategies.registry import registry, LLM

            if not any(
                due(e, report.day)
                for k, e in registry(self.pipeline.store).entries.items()
                if k != LLM and not e.candidate_source
            ):
                return {"skipped": "no research slots"}
        pipeline = copy(self.pipeline)
        selection = {r["symbol"]: r for r in report.data["candidates"] if r["selected"]}
        pipeline.config = replace(
            pipeline.config,
            registry_cycle=True,
            max_symbols=report.data["slots"],
            selection=selection,
        )
        return pipeline.run_cycle(
            report.data["selected"],
            agent_id=task.agent_id,
            trade_date=day,
            analysts=task.payload.get("analysts"),
        )

    def run_cycle(self, task: AgentTask) -> dict[str, Any]:
        if task.payload.get("discovery"):
            return self._selected(task)
        watchlist = task.payload.get("watchlist") or task.payload.get("symbols")
        if not isinstance(watchlist, list):
            raise ValueError("payload.watchlist must be a list of symbols")
        analysts = task.payload.get("analysts")
        return self.pipeline.run_cycle(
            [str(s) for s in watchlist],
            agent_id=task.agent_id,
            trade_date=task.payload.get("trade_date"),
            analysts=list(analysts) if analysts else None,
        )


class ParameterGovernanceTaskHandlers:
    def __init__(self, store: Repository):
        self.service = ParameterGovernanceService(store)

    def propose(self, task: AgentTask) -> dict[str, Any]:
        strategy_id = str(task.payload.get("strategy_id") or "").strip()
        parameters = (
            task.payload.get("proposed_parameters")
            or task.payload.get("parameters")
            or {}
        )
        if not isinstance(parameters, dict):
            raise ValueError("payload.proposed_parameters must be an object")
        change = self.service.propose(
            StrategyParameterChange(
                strategy_id=strategy_id,
                proposed_parameters=parameters,
                rationale=str(task.payload.get("rationale") or ""),
                evidence=task.payload.get("evidence")
                if isinstance(task.payload.get("evidence"), dict)
                else {},
                proposed_by=task.agent_id,
            )
        )
        return {"change": change.model_dump(mode="json")}

    def approve(self, task: AgentTask) -> dict[str, Any]:
        change_id = str(task.payload.get("change_id") or "").strip()
        if not change_id:
            raise ValueError("payload.change_id is required")
        proposed = self.service.store.get_parameter_change(change_id)
        if proposed and proposed.strategy_id == "discovery_v1":
            raise ValueError(
                "discovery weights require operator approval or weekly replay"
            )
        change = self.service.approve(change_id, approved_by=task.agent_id)
        snapshot = self.service.active_snapshot(change.strategy_id)
        return {
            "change": change.model_dump(mode="json"),
            "active_snapshot": snapshot.model_dump(mode="json") if snapshot else None,
        }


def build_default_worker(
    store: Repository,
    workflow: OrderWorkflow,
    ingestion: BarIngestionService | None = None,
    research: "ResearchService | None" = None,
) -> AgentTaskWorker:
    from .automation import evaluate

    worker = AgentTaskWorker(store)
    worker.before_execute = lambda: evaluate(workflow)
    sync = BrokerOrderSyncService(store, workflow.broker)
    worker.reconcile_on_restart = lambda: asyncio.run(sync.sync_submitted(limit=None))
    market_data = MarketDataTaskHandlers(store, workflow, ingestion)
    worker.register_all(_operations_routes(store, workflow, market_data))
    if research is None:
        from ..research.service import ResearchService, ResearchSetup

        research = ResearchService(
            store, ResearchSetup(ingestion=market_data.ingestion)
        )
    worker.register_all(_research_routes(workflow, research, market_data.ingestion))

    from ..assistants.triage.incidents import IncidentService

    triage = TriageTaskHandlers(store, build_triage_agent(store, workflow, research))
    worker.register_all(
        {
            "triage.scan": triage.scan,
            "triage.diagnose": triage.diagnose,
            "triage.eval": triage.eval,
        }
    )
    worker.after_batch = lambda summary: IncidentService(store).scan()
    return worker


def _operations_routes(
    store: Repository, workflow: OrderWorkflow, market_data: "MarketDataTaskHandlers"
) -> dict[str, TaskHandler]:
    """Task kinds for data, strategies, the broker and daily operations."""
    quant = QuantTaskHandlers(workflow)
    backtest = BacktestTaskHandlers(store)
    scoring = StrategyScoringTaskHandlers(store)
    portfolio = PortfolioTaskHandlers(workflow)
    broker = BrokerTaskHandlers(workflow)
    reviews = ScheduledReviews(store)
    protection = ProtectionTaskHandlers(workflow)
    oversight = BrokerOversightTaskHandlers(workflow)
    observation = ObservationTaskHandlers(store)
    live_safety = LiveSafetyTaskHandlers(workflow)
    daily_review = DailyReviewTaskHandlers(store)
    parameters = ParameterGovernanceTaskHandlers(store)
    return {
        "quant.momentum_proposal": quant.momentum_proposal,
        "market_data.ingest_bars": market_data.ingest_bars,
        "market_data.ingest_news": market_data.ingest_news,
        "discovery.collect": market_data.collect_screen,
        "market_data.ingest_fundamentals": market_data.ingest_fundamentals,
        "market_data.ingest_relations": market_data.ingest_relations,
        "market_data.quality_check": market_data.quality_check,
        "market_data.quote_snapshot": market_data.quote_snapshot,
        "market_data.tradability_check": market_data.tradability_check,
        "backtest.momentum": backtest.momentum,
        "strategy.score_backtests": scoring.score_backtests,
        "portfolio.sync": portfolio.sync,
        "broker.reconcile_submitted": broker.reconcile_submitted,
        "broker.sync_orders": broker.reconcile_submitted,
        "execution.review_approved": reviews.approved,
        "execution.submit_approved": broker.submit_approved,
        "credit.review_tiers": reviews.tiers,
        "protection.review": protection.review,
        "protection.place_exits": oversight.place_exits,
        "protection.sync_exits": oversight.sync_exits,
        "broker.decline_stale_approvals": oversight.decline_stale_approvals,
        "broker.audit_agent_orders": oversight.audit_agent_orders,
        "broker.realized_results": oversight.realized_results,
        "observation.record": observation.record,
        "observation.update": observation.update,
        "live.safety_check": live_safety.check,
        "worker.liveness": lambda task: worker_status(store),
        "daily_review.generate": daily_review.generate,
        "parameters.propose_change": parameters.propose,
        "parameters.approve_change": parameters.approve,
    }


def _research_routes(
    workflow: OrderWorkflow,
    research: "ResearchService",
    ingestion: BarIngestionService,
) -> dict[str, TaskHandler]:
    """Task kinds for research runs, their evaluation and the trading cycle."""
    from ..research.bridge.service import ResearchBridgeService
    from .cycle import PipelineService

    handlers = ResearchTaskHandlers(research, ResearchBridgeService(workflow))
    pipeline = PipelineService(workflow, research, ingestion, handlers.bridge)
    return {
        "retro.weekly": handlers.weekly,
        "research.analyze": handlers.analyze,
        "research.propose": handlers.propose,
        "research.settle_decisions": handlers.settle_decisions,
        "research.backtest": handlers.backtest,
        "research.mine_golden_cases": handlers.mine_golden_cases,
        "research.eval": handlers.eval,
        "pipeline.run_cycle": PipelineTaskHandlers(pipeline).run_cycle,
        "discovery.run": PipelineTaskHandlers(pipeline).discover,
    }


def build_triage_agent(
    store: Repository, workflow: OrderWorkflow, research: "ResearchService"
) -> "TriageAgent":
    """The triage agent on the research service's deep model and its budget."""
    from ..assistants.readonly_agent import AgentLimits
    from ..assistants.triage.agent import TriageAgent, TriageSources

    def safety_report():
        return asyncio.run(LiveSafetyService(store, workflow.broker).check())

    return TriageAgent(
        store,
        lambda: research.llms.deep,
        AgentLimits(
            max_run_seconds=research.settings.max_run_seconds,
            daily_token_budget=research.settings.daily_token_budget,
        ),
        TriageSources(safety_report=safety_report),
    )
