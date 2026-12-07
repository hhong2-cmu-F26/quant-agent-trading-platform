"""Run the research graph for a symbol and persist what the agents said and decided."""

from __future__ import annotations

import logging
import os
import time
from dataclasses import asdict, replace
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
from ..core.models import ResearchRun, ResearchRunStatus, utc_now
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
    ResearchGraphConfig,
    build_research_graph,
    initial_state,
)
from .llm.factory import LLMPair, LLMSettings
from .tools.market_tools import MarketDataToolkit
from .memory.decisions import DecisionMemory, Reflector
from .planner import is_dynamic, plan_analysts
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


class ResearchService:
    def __init__(
        self,
        store: Repository,
        llm_factory: Callable[[], LLMPair] | None = None,
        settings: LLMSettings | None = None,
        ingestion: BarIngestionService | None = None,
        research_vendor: YahooResearchVendor | None = None,
        graph_config: ResearchGraphConfig | None = None,
        profile_lookup: Callable[[str], dict] | None = None,
        checkpoint_dir: str | Path | None = None,
        use_memory: bool = True,
        data_sources: DataSources | None = None,
    ):
        self.store = store
        self.settings = settings or LLMSettings.from_env()
        self._models_before_governance: dict[str, str] | None = None
        self.gate_config = GateConfig.from_env()
        self._custom_llm_factory = llm_factory
        self._llm_factory = llm_factory or (
            lambda: LLMPair.from_settings(self.settings)
        )
        self._llms: LLMPair | None = None
        self.market_tools = MarketDataToolkit(
            store, ingestion or BarIngestionService(store)
        )
        self.research_vendor = research_vendor or YahooResearchVendor()
        self.data_sources = data_sources or DataSources.from_env(self.research_vendor)
        self.graph_config = graph_config or ResearchGraphConfig()
        self.profile_lookup = profile_lookup or self.research_vendor.company_profile
        # Resumable runs (upstream's checkpoint_enabled): a run that fails part way
        # resumes from its last completed node on the next analyze of the same
        # symbol, date and settings. Off unless TRADING_PLATFORM_RESEARCH_CHECKPOINTS is set.
        if checkpoint_dir is None and os.getenv(
            "TRADING_PLATFORM_RESEARCH_CHECKPOINTS", ""
        ).lower() in {"1", "true", "yes", "on"}:
            checkpoint_dir = cache_dir()
        self.checkpoint_dir = Path(checkpoint_dir) if checkpoint_dir else None
        self.memory = (
            DecisionMemory(
                store,
                self.market_tools,
                lambda: Reflector(self.llms.quick),
                guard_factory=self._run_guard,
            )
            if use_memory
            else None
        )

    def replica(self) -> "ResearchService":
        """A service with its own model settings and clients, for eval replays.

        A replay switches models to the parameters it tests; doing that on a
        separate instance keeps live runs on the shared service unaffected.
        """
        clone = ResearchService(
            self.store,
            llm_factory=self._custom_llm_factory,
            settings=self.settings,
            ingestion=self.market_tools.ingestion,
            research_vendor=self.research_vendor,
            graph_config=self.graph_config,
            profile_lookup=self.profile_lookup,
            use_memory=False,
            data_sources=self.data_sources,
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
        analysts: list[str] | None = None,
        agent_id: str | None = None,
        portfolio_context: str | None = None,
        past_context: str | None = None,
        *,
        parameters: dict[str, Any] | None = None,
        parameter_snapshot_id: str | None = None,
        instrument_context: str | None = None,
        tools: dict[str, tuple] | None = None,
        data_store: Repository | None = None,
        credit_agent_id: str | None = None,
    ) -> ResearchRun:
        """Run the graph for ``symbol`` on ``trade_date`` and save the run.

        An eval replay (research/evals/golden_eval.py) passes ``parameters`` to run with
        instead of the active snapshot's, a frozen ``instrument_context``, and
        ``tools`` that read only the case's stored data. Such a run is never
        checkpointed. ``data_store`` is where the analyst planner reads bars and
        documents (the case's frozen data in a replay); it defaults to the store.
        ``credit_agent_id`` names whose credit records the prompts show when it isn't
        ``agent_id``: a replay shows the original agent's records.
        """
        symbol = normalize_symbol(symbol)
        today = market_today()
        trade_date = trade_date or today
        datetime.strptime(trade_date, "%Y-%m-%d")  # validate
        if portfolio_context is None:
            portfolio_context = (
                render_portfolio_context(self.store, symbol)
                if trade_date == today
                else ""
            )
        if parameters is None:
            params, snapshot_id = active_research_parameters(self.store)
        else:
            params, snapshot_id = dict(parameters), parameter_snapshot_id
        self._use_models(params)
        config = apply_graph(self.graph_config, params)
        if analysts:
            config = ResearchGraphConfig(
                **{**config.__dict__, "analysts": tuple(analysts)}
            )

        guard = self._run_guard()
        spent = guard.spent_before
        if guard.daily_token_budget is not None and spent >= guard.daily_token_budget:
            self.store.audit(
                "research_budget_exhausted",
                symbol=symbol,
                trade_date=trade_date,
                tokens_spent_today=spent,
                daily_token_budget=self.settings.daily_token_budget,
            )
            raise BudgetExceeded(
                f"daily LLM token budget of {self.settings.daily_token_budget} is spent "
                f"({spent} tokens used today)"
            )
        if instrument_context is None:
            identity = resolve_instrument_identity(symbol, self.profile_lookup)
            instrument_context = build_instrument_context(
                symbol, "stock", identity, trade_date
            )
        analyst_plan = None
        if is_dynamic(params):
            # An explicit analyst list (a scheduled cycle's, say) is the set the
            # planner may narrow, as the approved list is otherwise.
            config, analyst_plan = plan_analysts(
                self.llms.quick,
                data_store or self.store,
                symbol,
                trade_date,
                config,
                callbacks=[guard],
            )
            try:
                guard.check()
            except BudgetExceeded:
                # No run is saved, so its usage would otherwise go uncounted.
                if guard.calls:
                    self.store.audit(
                        PLANNER_USAGE_EVENT,
                        budget_date=budget_day(),
                        symbol=symbol,
                        **{k: v for k, v in guard.usage().items() if k != "calls"},
                    )
                raise
        run = ResearchRun(
            symbol=symbol,
            trade_date=trade_date,
            agent_id=agent_id,
            analysts=list(config.analysts),
            provider=self.settings.provider,
            deep_model=self.settings.deep_model,
            quick_model=self.settings.quick_model,
            instrument_context=instrument_context,
            portfolio_context=portfolio_context,
            past_context=past_context or "",
            parameter_snapshot_id=snapshot_id,
            analyst_plan=analyst_plan,
            broker_mode=os.getenv("TRADING_PLATFORM_BROKER_GATEWAY", "mock")
            .strip()
            .lower(),
        )
        self.store.save_research_run(run)
        self.store.audit(
            "research_run_started",
            research_run_id=run.id,
            symbol=symbol,
            trade_date=trade_date,
            analysts=run.analysts,
            analyst_plan_reason=(analyst_plan or {}).get("reason"),
            deep_model=run.deep_model,
            quick_model=run.quick_model,
            parameter_snapshot_id=snapshot_id,
        )

        started = time.monotonic()
        ledger: EvidenceLedger | None = None
        try:
            if past_context is None and self.memory is not None:
                self.memory.settle_pending(symbol, guard=guard)
                guard.check()
                run.past_context = self.memory.past_context(
                    symbol, as_of=trade_date, agent_id=agent_id
                )
            if records_shown(params):
                run.credit_records = self._credit_records(run, params, credit_agent_id)
            state = initial_state(
                symbol,
                trade_date,
                instrument_context=run.instrument_context,
                portfolio_context=portfolio_context,
                past_context=run.past_context,
                credit_records=run.credit_records,
            )
            invoke_config: dict[str, Any] = {
                "recursion_limit": config.recursion_limit,
                "callbacks": [guard],
            }
            if self.checkpoint_dir is None or tools is not None:
                ledger = EvidenceLedger()
                final = build_research_graph(
                    self.llms, tools or self.tools(), config, evidence=ledger
                ).invoke(state, invoke_config)
            else:
                final, ledger = self._invoke_resumable(
                    run, config, state, invoke_config
                )
        except Exception as exc:
            run.evidence = [item.as_dict() for item in ledger.items()] if ledger else []
            run.status = ResearchRunStatus.FAILED
            run.error = f"{type(exc).__name__}: {exc}"
            run.completed_at = utc_now()
            run.duration_seconds = round(time.monotonic() - started, 3)
            run.usage = guard.usage()
            self.store.save_research_run(run)
            self.store.audit(
                "research_run_failed",
                research_run_id=run.id,
                symbol=symbol,
                error=run.error,
                total_tokens=guard.total_tokens,
            )
            raise

        self._fill(run, final)
        gate = self._check_evidence(run, ledger, params)
        run.status = ResearchRunStatus.COMPLETED
        run.completed_at = utc_now()
        run.duration_seconds = round(time.monotonic() - started, 3)
        run.usage = guard.usage()
        self.store.save_research_run(run)
        self.store.audit(
            "research_run_completed",
            research_run_id=run.id,
            symbol=symbol,
            trade_date=trade_date,
            rating=run.rating,
            evidence_gate_passed=gate["passed"],
            missing_leans=missing_leans(run.reports, run.analyst_leans),
            duration_seconds=run.duration_seconds,
            total_tokens=guard.total_tokens,
            call_count=len(guard.calls),
        )
        return run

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
        gate = check_claims(claims, ledger, config)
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

    def _invoke_resumable(
        self,
        run: ResearchRun,
        config: ResearchGraphConfig,
        state: dict[str, Any],
        invoke_config: dict[str, Any],
    ) -> tuple[dict[str, Any], EvidenceLedger]:
        signature = run_signature(
            ",".join(config.analysts),
            config.max_tool_rounds,
            config.max_debate_rounds,
            config.max_risk_rounds,
            # Every other graph setting too, so a retry under any other shape starts fresh.
            sorted((k, str(v)) for k, v in asdict(config).items()),
            self.settings.provider,
            self.settings.deep_model,
            self.settings.quick_model,
            run.instrument_context,
            run.portfolio_context,
            run.past_context,
            sorted(run.credit_records.items()),
        )
        thread = checkpoint_thread_id(run.symbol, run.trade_date, signature)
        # Two runs with the same inputs (the worker and the dashboard, say) share a thread:
        # the second waits for the first, then finds its checkpoint cleared and starts fresh.
        self.checkpoint_dir.mkdir(parents=True, exist_ok=True)
        with locked(self.checkpoint_dir / f"run-{thread}"):
            return self._invoke_thread(
                run, config, state, invoke_config, signature, thread
            )

    def _invoke_thread(
        self,
        run: ResearchRun,
        config: ResearchGraphConfig,
        state: dict[str, Any],
        invoke_config: dict[str, Any],
        signature: str,
        thread: str,
    ) -> tuple[dict[str, Any], EvidenceLedger]:
        step = checkpoint_step(
            self.checkpoint_dir, run.symbol, run.trade_date, signature
        )
        # Evidence is kept beside the checkpoint so a resumed run keeps its ids.
        ledger = EvidenceLedger(self.checkpoint_dir / f"evidence-{thread}.jsonl")
        with get_checkpointer(self.checkpoint_dir, run.symbol) as saver:
            graph = build_research_graph(
                self.llms, self.tools(), config, checkpointer=saver, evidence=ledger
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
                {**invoke_config, "configurable": {"thread_id": thread}},
            )
        clear_checkpoint(self.checkpoint_dir, run.symbol, run.trade_date, signature)
        evidence = EvidenceLedger()
        for item in ledger.items():
            evidence.add(item.tool, item.args, item.text)
        ledger.clear_file()
        return final, evidence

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


__all__ = ["ResearchService", "DEFAULT_ANALYSTS"]
