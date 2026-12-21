"""Run the research graph for a symbol and persist what the agents said and decided."""

from __future__ import annotations

import logging
import os
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from collections.abc import Callable
from datetime import datetime
from typing import Any

from .credit.ledger import CreditConfig
from .credit.prompts import credit_records, records_shown
from .credit.leans import missing_leans, run_leans
from ..data.date_window import market_today
from ..data.ingestion import BarIngestionService
from ..data.files import locked
from ..data.symbols import normalize_symbol
from ..data.vendors.yahoo_research import YahooResearchVendor
from ..core.env import env_flag
from ..core.models import ResearchRun, ResearchRunStatus, is_eval_run, utc_now
from ..core.store import Repository
from ..data.config import cache_dir
from .graph.checkpointer import (
    checkpoint_step,
    clear_checkpoint,
    get_checkpointer,
    run_signature,
)
from .graph.checkpointer import thread_id as checkpoint_thread_id
from .llm.budget import (
    PLANNER_USAGE_EVENT,
    BudgetExceeded,
    budget_day,
    RunGuard,
    tokens_spent_today,
)
from .graph.context import build_instrument_context, resolve_instrument_identity
from .parameters import MODEL_KEYS, active_research_parameters, apply_graph
from .tools.evidence import EvidenceLedger, GateConfig, check_claims
from .graph.build import (
    DEFAULT_ANALYSTS,
    GraphContext,
    GraphHooks,
    ResearchGraphConfig,
    build_research_graph,
    initial_state,
)
from .llm.factory import LLMPair, LLMSettings
from .tools.market_tools import MarketDataToolkit
from .memory.decisions import DecisionMemory, Reflector
from .planner import PlanRequest, is_dynamic, plan_analysts
from .tools.portfolio_context import render_portfolio_context
from .graph.rating import run_rating
from .tools.research_tools import (
    DataSources,
    SentimentFeeds,
    build_fundamentals_tools,
    build_news_tools,
    build_robinhood_market_tools,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ResearchSetup:
    """What a research service is built from; anything left None is built from the
    environment. ``checkpoint_dir`` makes runs resumable (None reads
    TRADING_PLATFORM_RESEARCH_CHECKPOINTS), and ``use_memory`` off skips settling and
    recalling past decisions."""

    llm_factory: Callable[[], LLMPair] | None = None
    settings: LLMSettings | None = None
    ingestion: BarIngestionService | None = None
    research_vendor: YahooResearchVendor | None = None
    graph_config: ResearchGraphConfig | None = None
    profile_lookup: Callable[[str], dict] | None = None
    checkpoint_dir: str | Path | None = None
    use_memory: bool = True
    data_sources: DataSources | None = None


@dataclass(frozen=True)
class RunOptions:
    """How one analyze call runs, beyond its symbol and date.

    ``analysts`` narrows the graph and ``agent_id`` is who asked.
    ``portfolio_context`` and ``past_context`` replace the ones built from the store
    (a given ``past_context`` also skips settling and recalling past decisions).

    An eval replay (research/evals/golden_eval.py) passes ``parameters`` to run with
    instead of the active snapshot's, a frozen ``instrument_context``, and
    ``tools`` that read only the case's stored data. Such a run is never
    checkpointed. ``data_store`` is where the analyst planner reads bars and
    documents (the case's frozen data in a replay); it defaults to the store.
    ``credit_agent_id`` names whose credit records the prompts show when it isn't
    ``agent_id``: a replay shows the original agent's records.
    """

    analysts: list[str] | None = None
    agent_id: str | None = None
    portfolio_context: str | None = None
    past_context: str | None = None
    parameters: dict[str, Any] | None = None
    parameter_snapshot_id: str | None = None
    instrument_context: str | None = None
    tools: dict[str, tuple] | None = None
    data_store: Repository | None = None
    credit_agent_id: str | None = None
    selection: dict[str, Any] | None = None


class ResearchService:
    def __init__(self, store: Repository, setup: ResearchSetup | None = None):
        setup = setup or ResearchSetup()
        self.store = store
        self.setup = setup
        self.settings = setup.settings or LLMSettings.from_env()
        self._models_before_governance: dict[str, str] | None = None
        self.gate_config = GateConfig.from_env()
        self._llm_factory = setup.llm_factory or (
            lambda: LLMPair.from_settings(self.settings)
        )
        self._llms: LLMPair | None = None
        self.market_tools = MarketDataToolkit(
            store, setup.ingestion or BarIngestionService(store)
        )
        self.research_vendor = setup.research_vendor or YahooResearchVendor()
        self.data_sources = setup.data_sources or DataSources.from_env(
            self.research_vendor
        )
        self.graph_config = setup.graph_config or ResearchGraphConfig()
        self.profile_lookup = (
            setup.profile_lookup or self.research_vendor.company_profile
        )
        # Resumable runs (upstream's checkpoint_enabled): a run that fails part way
        # resumes from its last completed node on the next analyze of the same
        # symbol, date and settings. Off unless TRADING_PLATFORM_RESEARCH_CHECKPOINTS is set.
        checkpoint_dir = setup.checkpoint_dir
        if checkpoint_dir is None and env_flag(
            "TRADING_PLATFORM_RESEARCH_CHECKPOINTS", False
        ):
            checkpoint_dir = cache_dir()
        self.checkpoint_dir = Path(checkpoint_dir) if checkpoint_dir else None
        self.memory = (
            DecisionMemory(
                store,
                self.market_tools,
                lambda: Reflector(self.llms.quick),
                guard_factory=self._run_guard,
            )
            if setup.use_memory
            else None
        )

    def replica(self) -> "ResearchService":
        """A service with its own model settings and clients, for eval replays.

        A replay switches models to the parameters it tests; doing that on a
        separate instance keeps live runs on the shared service unaffected.
        """
        clone = ResearchService(
            self.store,
            replace(
                self.setup,
                settings=self.settings,
                ingestion=self.market_tools.ingestion,
                research_vendor=self.research_vendor,
                graph_config=self.graph_config,
                profile_lookup=self.profile_lookup,
                checkpoint_dir=None,
                use_memory=False,
                data_sources=self.data_sources,
            ),
        )
        clone.gate_config = self.gate_config
        # Governed model switches restore to the models in force before governance.
        if self._models_before_governance is not None:
            clone.settings = replace(self.settings, **self._models_before_governance)
        return clone

    @property
    def llms(self) -> LLMPair:
        if self._llms is None:
            self._llms = self._llm_factory()
        return self._llms

    def tools(self) -> dict[str, tuple]:
        return {
            "market": self.market_tools.as_tools()
            + build_robinhood_market_tools(self.data_sources),
            "news": build_news_tools(
                self.research_vendor, self.data_sources, self.store
            ),
            "fundamentals": build_fundamentals_tools(
                self.research_vendor, self.data_sources, self.store
            ),
            "social": SentimentFeeds(self.data_sources, self.store),
        }

    def analyze(
        self,
        symbol: str,
        trade_date: str | None = None,
        options: RunOptions | None = None,
    ) -> ResearchRun:
        """Run the graph for ``symbol`` on ``trade_date`` (default: today in New York)
        and save the run."""
        return _Analysis(self, symbol, trade_date, options or RunOptions()).run()

    def _use_models(self, params: dict[str, Any]) -> None:
        """Switch to the approved models; the chat clients are rebuilt only when they change.

        Only the model names are governed. The models the settings had before a governed
        change are restored once no approved snapshot names a model.
        """
        governed = {key: params[key] for key in MODEL_KEYS if key in params}
        current = {key: getattr(self.settings, key) for key in MODEL_KEYS}
        base = self._models_before_governance or current
        wanted = {**base, **governed}
        self._models_before_governance = base if governed else None
        if wanted != current:
            self.settings = replace(self.settings, **wanted)
            self._llms = None

    def _check_evidence(
        self, run: ResearchRun, ledger: EvidenceLedger, params: dict[str, Any]
    ) -> dict[str, Any]:
        """Keep the run's evidence and check the decision's claims against it."""
        config = self.gate_config
        if "evidence_min_cited_share" in params:
            config = replace(
                config, min_cited_share=float(params["evidence_min_cited_share"])
            )
        run.evidence = [item.as_dict() for item in ledger.items()]
        claims = (run.portfolio_decision or {}).get("claims") or []
        gate = check_claims(claims, ledger, config, decision=run.portfolio_decision)
        run.evidence_gate = gate
        self.store.audit(
            "research_evidence_checked",
            research_run_id=run.id,
            symbol=run.symbol,
            passed=gate["passed"],
            enforced=gate["enforced"],
            cited_share=gate["cited_share"],
            evidence_count=gate["evidence_count"],
            reasons=gate["reasons"],
        )
        return gate

    def _run_guard(self) -> RunGuard:
        budget = self.settings.daily_token_budget
        spent = tokens_spent_today(self.store) if budget is not None else 0
        return RunGuard(self.settings.max_run_seconds, budget, spent_before=spent)

    def _credit_records(
        self, run: ResearchRun, params: dict[str, Any], agent_id: str | None
    ) -> dict[str, str]:
        """The record blocks for the run's prompts; none if they can't be built.

        A failure here mustn't stop the research: the run goes ahead without them,
        and the audit log says why.
        """
        try:
            return credit_records(
                self.store, run, CreditConfig.from_params(params), agent_id=agent_id
            )
        except Exception as exc:  # noqa: BLE001 - the records are advisory
            self.store.audit(
                "credit_records_failed",
                research_run_id=run.id,
                error=f"{type(exc).__name__}: {exc}",
            )
            return {}

    @staticmethod
    def _fill(run: ResearchRun, final: dict[str, Any]) -> None:
        run.reports = {
            key: final.get(key, "") or ""
            for key in (
                "market_report",
                "news_report",
                "fundamentals_report",
                "sentiment_report",
            )
            if final.get(key)
        }
        run.investment_debate = final.get("investment_debate_state", {}).get(
            "history", ""
        )
        run.investment_plan = final.get("investment_plan", "") or ""
        run.trader_plan = final.get("trader_investment_plan", "") or ""
        run.trader_proposal = final.get("trader_proposal")
        run.risk_debate = final.get("risk_debate_state", {}).get("history", "")
        run.final_decision = final.get("final_trade_decision", "") or ""
        run.portfolio_decision = final.get("portfolio_decision")
        run.rating = run_rating(final)
        run.analyst_leans = run_leans(run.reports)


class _Analysis:
    """One analyze call; its steps share the run's inputs (a method object)."""

    def __init__(
        self,
        service: ResearchService,
        symbol: str,
        trade_date: str | None,
        options: RunOptions,
    ):
        self.service = service
        self.store = service.store
        self.options = options
        self.symbol = normalize_symbol(symbol)
        today = market_today()
        # Validated and stored canonically: dates are compared as ISO strings, and
        # "2025-1-2" would sort after "2025-01-03".
        self.trade_date = (
            f"{datetime.strptime(trade_date or today, '%Y-%m-%d'):%Y-%m-%d}"
        )
        self.portfolio_context = options.portfolio_context
        if self.portfolio_context is None:
            self.portfolio_context = (
                render_portfolio_context(self.store, self.symbol)
                if self.trade_date == today
                else ""
            )
        if options.parameters is None:
            self.params, self.snapshot_id = active_research_parameters(self.store)
        else:
            self.params = dict(options.parameters)
            self.snapshot_id = options.parameter_snapshot_id
        service._use_models(self.params)
        self.config = apply_graph(service.graph_config, self.params)
        if options.analysts:
            self.config = ResearchGraphConfig(
                **{**self.config.__dict__, "analysts": tuple(options.analysts)}
            )
        self.guard = service._run_guard()

    def run(self) -> ResearchRun:
        self._check_budget()
        instrument_context = self.options.instrument_context
        if instrument_context is None:
            identity = resolve_instrument_identity(
                self.symbol, self.service.profile_lookup
            )
            instrument_context = build_instrument_context(
                self.symbol, "stock", identity, self.trade_date
            )
        analyst_plan = self._plan() if is_dynamic(self.params) else None
        run = self._start(instrument_context, analyst_plan)
        started = time.monotonic()
        final, ledger = self._invoke(run, started)
        self._complete(run, final, ledger, started)
        return run

    def _check_budget(self) -> None:
        spent = self.guard.spent_before
        budget = self.guard.daily_token_budget
        if budget is not None and spent >= budget:
            self.store.audit(
                "research_budget_exhausted",
                symbol=self.symbol,
                trade_date=self.trade_date,
                tokens_spent_today=spent,
                daily_token_budget=self.service.settings.daily_token_budget,
            )
            raise BudgetExceeded(
                f"daily LLM token budget of {self.service.settings.daily_token_budget} is spent "
                f"({spent} tokens used today)"
            )

    def _plan(self) -> dict[str, Any] | None:
        """Let the planner pick the analysts; returns its plan."""
        # An explicit analyst list (a scheduled cycle's, say) is the set the
        # planner may narrow, as the approved list is otherwise.
        self.config, analyst_plan = plan_analysts(
            self.service.llms.quick,
            self.options.data_store or self.store,
            PlanRequest(self.symbol, self.trade_date, self.config),
            callbacks=[self.guard],
        )
        try:
            self.guard.check()
        except BudgetExceeded:
            # No run is saved, so its usage would otherwise go uncounted.
            if self.guard.calls:
                self.store.audit(
                    PLANNER_USAGE_EVENT,
                    budget_date=budget_day(),
                    symbol=self.symbol,
                    **{k: v for k, v in self.guard.usage().items() if k != "calls"},
                )
            raise
        return analyst_plan

    def _start(
        self, instrument_context: str, analyst_plan: dict[str, Any] | None
    ) -> ResearchRun:
        settings = self.service.settings
        run = ResearchRun(
            symbol=self.symbol,
            trade_date=self.trade_date,
            agent_id=self.options.agent_id,
            selection=self.options.selection or {"reason": "direct request"},
            analysts=list(self.config.analysts),
            provider=settings.provider,
            deep_model=settings.deep_model,
            quick_model=settings.quick_model,
            instrument_context=instrument_context,
            portfolio_context=self.portfolio_context,
            past_context=self.options.past_context or "",
            parameter_snapshot_id=self.snapshot_id,
            analyst_plan=analyst_plan,
            broker_mode=os.getenv("TRADING_PLATFORM_BROKER_GATEWAY", "mock")
            .strip()
            .lower(),
        )
        self.store.save_research_run(run)
        self.store.audit(
            "research_run_started",
            research_run_id=run.id,
            symbol=self.symbol,
            trade_date=self.trade_date,
            analysts=run.analysts,
            analyst_plan_reason=(analyst_plan or {}).get("reason"),
            deep_model=run.deep_model,
            quick_model=run.quick_model,
            parameter_snapshot_id=self.snapshot_id,
        )
        return run

    def _invoke(
        self, run: ResearchRun, started: float
    ) -> tuple[dict[str, Any], EvidenceLedger]:
        """Run the graph; a failure is saved on the run before it propagates."""
        service, guard = self.service, self.guard
        ledger: EvidenceLedger | None = None
        try:
            if self.options.past_context is None and service.memory is not None:
                service.memory.settle_pending(self.symbol, guard=guard)
                guard.check()
                run.past_context = service.memory.past_context(
                    self.symbol, as_of=self.trade_date, agent_id=self.options.agent_id
                )
            if records_shown(self.params):
                run.credit_records = service._credit_records(
                    run, self.params, self.options.credit_agent_id
                )
            state = initial_state(
                self.symbol,
                self.trade_date,
                GraphContext(
                    instrument=run.instrument_context,
                    portfolio=self.portfolio_context,
                    past=run.past_context,
                    credit_records=run.credit_records,
                ),
            )
            if service.checkpoint_dir is None or self.options.tools is not None:
                ledger = EvidenceLedger()
                final = build_research_graph(
                    service.llms,
                    self.options.tools or service.tools(),
                    self.config,
                    GraphHooks(evidence=ledger),
                ).invoke(state, self._invoke_config())
                return final, ledger
            final, ledger = self._invoke_resumable(run, state)
            return final, ledger
        except Exception as exc:
            self._fail(run, ledger, exc, started)
            raise

    def _invoke_config(self) -> dict[str, Any]:
        return {
            "recursion_limit": self.config.recursion_limit,
            "callbacks": [self.guard],
        }

    def _fail(
        self,
        run: ResearchRun,
        ledger: EvidenceLedger | None,
        exc: Exception,
        started: float,
    ) -> None:
        run.evidence = [item.as_dict() for item in ledger.items()] if ledger else []
        run.status = ResearchRunStatus.FAILED
        run.error = f"{type(exc).__name__}: {exc}"
        run.completed_at = utc_now()
        run.duration_seconds = round(time.monotonic() - started, 3)
        run.usage = self.guard.usage()
        self.store.save_research_run(run)
        self.store.audit(
            "research_run_failed",
            research_run_id=run.id,
            symbol=self.symbol,
            error=run.error,
            total_tokens=self.guard.total_tokens,
        )

    def _complete(
        self,
        run: ResearchRun,
        final: dict[str, Any],
        ledger: EvidenceLedger,
        started: float,
    ) -> None:
        self.service._fill(run, final)
        gate = self.service._check_evidence(run, ledger, self.params)
        run.status = ResearchRunStatus.COMPLETED
        run.completed_at = utc_now()
        run.duration_seconds = round(time.monotonic() - started, 3)
        run.usage = self.guard.usage()
        self.store.save_research_run(run)
        self.store.audit(
            "research_run_completed",
            research_run_id=run.id,
            symbol=self.symbol,
            trade_date=self.trade_date,
            rating=run.rating,
            evidence_gate_passed=gate["passed"],
            missing_leans=missing_leans(run.reports, run.analyst_leans),
            duration_seconds=run.duration_seconds,
            total_tokens=self.guard.total_tokens,
            call_count=len(self.guard.calls),
        )

        from ..ops.automation import current, quality, trip

        if current(self.store).level == "auto" and quality(self.store, utc_now()):
            trip(self.store, "reasoning_quality")

    def _invoke_resumable(
        self, run: ResearchRun, state: dict[str, Any]
    ) -> tuple[dict[str, Any], EvidenceLedger]:
        config, settings = self.config, self.service.settings
        signature = run_signature(
            ",".join(config.analysts),
            config.max_tool_rounds,
            config.max_debate_rounds,
            config.max_risk_rounds,
            # Every other graph setting too, so a retry under any other shape starts fresh.
            sorted((k, str(v)) for k, v in asdict(config).items()),
            settings.provider,
            settings.deep_model,
            settings.quick_model,
            run.instrument_context,
            run.portfolio_context,
            run.past_context,
            sorted(run.credit_records.items()),
        )
        thread = checkpoint_thread_id(run.symbol, run.trade_date, signature)
        # Two runs with the same inputs (the worker and the dashboard, say) share a thread:
        # the second waits for the first, then finds its checkpoint cleared and starts fresh.
        checkpoint_dir = self.service.checkpoint_dir
        checkpoint_dir.mkdir(parents=True, exist_ok=True)
        with locked(checkpoint_dir / f"run-{thread}"):
            return self._invoke_thread(run, state, signature, thread)

    def _invoke_thread(
        self, run: ResearchRun, state: dict[str, Any], signature: str, thread: str
    ) -> tuple[dict[str, Any], EvidenceLedger]:
        service = self.service
        checkpoint_dir = service.checkpoint_dir
        step = checkpoint_step(checkpoint_dir, run.symbol, run.trade_date, signature)
        # Evidence is kept beside the checkpoint so a resumed run keeps its ids.
        ledger = EvidenceLedger(checkpoint_dir / f"evidence-{thread}.jsonl")
        with get_checkpointer(checkpoint_dir, run.symbol) as saver:
            graph = build_research_graph(
                service.llms,
                service.tools(),
                self.config,
                GraphHooks(checkpointer=saver, evidence=ledger),
            )
            if step is not None:
                run.resumed_from_step = step
                self.store.audit(
                    "research_run_resumed",
                    research_run_id=run.id,
                    symbol=run.symbol,
                    trade_date=run.trade_date,
                    step=step,
                )
            # LangGraph resumes an interrupted thread when invoked with None.
            final = graph.invoke(
                None if step is not None else state,
                {**self._invoke_config(), "configurable": {"thread_id": thread}},
            )
        clear_checkpoint(checkpoint_dir, run.symbol, run.trade_date, signature)
        evidence = EvidenceLedger()
        for item in ledger.items():
            evidence.add(item.tool, item.args, item.text)
        ledger.clear_file()
        return final, evidence


def list_run_summaries(
    store: Repository,
    symbol: str | None = None,
    limit: int = 50,
    include_evals: bool = False,
) -> list[ResearchRun]:
    """Runs with each evidence item cut to its id, tool and args (the text can be large).

    Eval replay runs are left out unless ``include_evals`` is set."""
    runs = store.list_research_runs(
        symbol=symbol, limit=limit if include_evals else 10_000
    )
    if not include_evals:
        runs = [run for run in runs if not is_eval_run(run)][:limit]
    return [
        run.model_copy(
            update={
                "evidence": [
                    {key: item.get(key) for key in ("id", "tool", "args")}
                    for item in run.evidence
                ]
            }
        )
        for run in runs
    ]


__all__ = [
    "ResearchService",
    "ResearchSetup",
    "RunOptions",
    "DEFAULT_ANALYSTS",
    "list_run_summaries",
]
