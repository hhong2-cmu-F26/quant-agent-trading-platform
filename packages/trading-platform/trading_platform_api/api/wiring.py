"""The store and the services the routes use, built once when the API starts.

Routers read these as attributes of this module (``wiring.repository``) at request
time, so reloading this module, or patching one of its names, takes effect for
every route.
"""

from __future__ import annotations

import asyncio
import os

from ..broker.factory import build_broker_gateway_from_env
from ..core.market_data import DataQualityChecker, FeatureEngine
from ..core.paths import default_data_dir
from ..core.sqlite_store import SQLiteStore
from ..data.ingestion import BarIngestionService
from ..ops.agent_os import AgentOS
from ..ops.daily_review import DailyReviewService
from ..ops.observations import ObservationService
from ..ops.worker import build_default_worker
from ..research.bridge.service import ResearchBridgeService
from ..research.service import ResearchService, ResearchSetup
from ..strategies.paper import PaperTradingEngine
from ..strategies.parameter_governance import ParameterGovernanceService
from ..trading.execution_policy import ExecutionPolicy, ExecutionPolicyConfig
from ..trading.live_safety import LiveSafetyService
from ..trading.order_sync import BrokerOrderSyncService
from ..trading.orders import OrderWorkflow
from ..trading.portfolio_sync import PortfolioSyncService
from ..trading.reconciliation import ReconciliationService
from ..trading.risk import PortfolioRiskEngine

DEFAULT_DB_PATH = default_data_dir() / "trading_platform.db"
repository = SQLiteStore(os.getenv("TRADING_PLATFORM_DB_PATH", str(DEFAULT_DB_PATH)))
agent_os = AgentOS(repository)
order_workflow = OrderWorkflow(
    repository,
    PortfolioRiskEngine(repository),
    build_broker_gateway_from_env(repository),
    ExecutionPolicy(ExecutionPolicyConfig.from_env()),
)
feature_engine = FeatureEngine()
quality_checker = DataQualityChecker()
bar_ingestion = BarIngestionService(repository)
paper_engine = PaperTradingEngine()
reconciliation_service = ReconciliationService(repository)
observation_service = ObservationService(repository)
portfolio_sync_service = PortfolioSyncService(repository, order_workflow.broker)
broker_order_sync_service = BrokerOrderSyncService(repository, order_workflow.broker)
daily_review_service = DailyReviewService(repository)
parameter_governance_service = ParameterGovernanceService(repository)
research_service = ResearchService(repository, ResearchSetup(ingestion=bar_ingestion))
research_bridge = ResearchBridgeService(order_workflow)
task_worker = build_default_worker(
    repository, order_workflow, bar_ingestion, research_service
)


def oversight():
    from ..broker.oversight import BrokerOversightService, OversightConfig

    return BrokerOversightService(
        repository, order_workflow.broker, OversightConfig.from_env()
    )


def agent_limits():
    from ..assistants.readonly_agent import AgentLimits

    return AgentLimits(
        max_run_seconds=research_service.settings.max_run_seconds,
        daily_token_budget=research_service.settings.daily_token_budget,
    )


def triage_agent():
    from ..assistants.triage.agent import TriageAgent, TriageSources

    async def _report():
        return await LiveSafetyService(repository, order_workflow.broker).check()

    return TriageAgent(
        repository,
        lambda: research_service.llms.deep,
        agent_limits(),
        TriageSources(safety_report=lambda: asyncio.run(_report())),
    )


def desk_agent():
    from ..assistants.desk import DeskAgent

    return DeskAgent(repository, lambda: research_service.llms.deep, agent_limits())
