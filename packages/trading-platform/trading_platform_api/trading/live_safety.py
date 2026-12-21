from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from ..broker.halt import HaltGuard
from ..broker.gateway import BrokerGateway
from ..core.models import (
    LiveSafetyIssue,
    LiveSafetyReport,
    ProposalStatus,
    SafetySeverity,
    utc_now,
)
from ..core.store import Repository


@dataclass(frozen=True)
class LiveSafetyConfig:
    max_pending_tasks: int = 100
    max_running_tasks: int = 10
    max_market_data_age_seconds: int = 86_400
    max_submitted_order_age_seconds: int = 3_600
    position_quantity_tolerance: float = 1e-8


class LiveSafetyService:
    """Read-only live safety audit for operator and worker checks."""

    def __init__(
        self,
        store: Repository,
        broker: BrokerGateway,
        config: LiveSafetyConfig | None = None,
    ):
        self.store = store
        self.broker = broker
        broker.halt_guard = HaltGuard(store, broker.broker_name)
        self.config = config or LiveSafetyConfig()

    async def check(self) -> LiveSafetyReport:
        issues: list[LiveSafetyIssue] = []
        checks: dict = {}
        now = utc_now()

        self._check_task_load(issues, checks)
        self._check_account(issues, checks)
        self._check_duplicate_strategy_tasks(issues, checks)
        self._check_market_data_staleness(issues, checks, now)
        self._check_submitted_orders(issues, checks, now)
        await self._check_position_consistency(issues, checks)
        await self._check_unknown_agent_orders(issues, checks)

        report = LiveSafetyReport(
            checked_at=now,
            passed=not any(issue.severity == SafetySeverity.ERROR for issue in issues),
            issue_count=len(issues),
            issues=issues,
            checks=checks,
        )
        self.store.audit(
            "live_safety_checked",
            passed=report.passed,
            issue_count=report.issue_count,
            error_codes=sorted(
                {
                    issue.code
                    for issue in issues
                    if issue.severity == SafetySeverity.ERROR
                }
            ),
            error_count=len(
                [issue for issue in issues if issue.severity == SafetySeverity.ERROR]
            ),
        )
        if not report.passed:
            from ..ops.automation import trip

            codes = {
                "position_mismatch": "reconciliation",
                "unknown_agent_orders": "unknown_orders",
            }
            trip(
                self.store,
                "live_safety",
                *(codes[i.code] for i in issues if i.code in codes),
            )
        return report

    def _check_task_load(self, issues: list[LiveSafetyIssue], checks: dict) -> None:
        pending = self.store.list_tasks(status="pending", limit=10_000)
        running = self.store.list_tasks(status="running", limit=10_000)
        checks["pending_task_count"] = len(pending)
        checks["running_task_count"] = len(running)
        if len(pending) > self.config.max_pending_tasks:
            issues.append(
                LiveSafetyIssue(
                    code="pending_task_backlog",
                    severity=SafetySeverity.WARNING,
                    message="pending task backlog exceeds configured limit",
                    details={
                        "count": len(pending),
                        "limit": self.config.max_pending_tasks,
                    },
                )
            )
        if len(running) > self.config.max_running_tasks:
            issues.append(
                LiveSafetyIssue(
                    code="too_many_running_tasks",
                    severity=SafetySeverity.ERROR,
                    message="running task count exceeds configured limit",
                    details={
                        "count": len(running),
                        "limit": self.config.max_running_tasks,
                    },
                )
            )

    def _check_account(self, issues: list[LiveSafetyIssue], checks: dict) -> None:
        account = self.store.get_account_state()
        checks["account_present"] = account is not None
        if account is None:
            issues.append(
                LiveSafetyIssue(
                    code="missing_account_state",
                    severity=SafetySeverity.ERROR,
                    message="account state is missing; sync portfolio before live trading",
                )
            )
            return
        checks["account_equity"] = account.equity
        checks["buying_power"] = account.buying_power
        if account.equity <= 0:
            issues.append(
                LiveSafetyIssue(
                    code="non_positive_equity",
                    severity=SafetySeverity.ERROR,
                    message="account equity must be positive",
                    details={"equity": account.equity},
                )
            )
        if account.buying_power < 0:
            issues.append(
                LiveSafetyIssue(
                    code="negative_buying_power",
                    severity=SafetySeverity.ERROR,
                    message="buying power cannot be negative",
                    details={"buying_power": account.buying_power},
                )
            )

    def _check_duplicate_strategy_tasks(
        self, issues: list[LiveSafetyIssue], checks: dict
    ) -> None:
        active_tasks = self.store.list_tasks(
            status="pending", limit=10_000
        ) + self.store.list_tasks(status="running", limit=10_000)
        grouped: dict[tuple[str, str, str], list[str]] = {}
        for task in active_tasks:
            if task.kind not in {
                "quant.momentum_proposal",
                "backtest.momentum",
                "market_data.quality_check",
            }:
                continue
            symbol = str(
                task.payload.get("symbol") or task.payload.get("symbols") or ""
            ).upper()
            timeframe = str(
                task.payload.get("timeframe") or task.payload.get("lookback") or ""
            )
            grouped.setdefault((task.kind, symbol, timeframe), []).append(task.id)
        duplicates = {
            ":".join(key): ids
            for key, ids in grouped.items()
            if key[1] and len(ids) > 1
        }
        checks["duplicate_strategy_task_groups"] = len(duplicates)
        for key, ids in duplicates.items():
            issues.append(
                LiveSafetyIssue(
                    code="duplicate_strategy_task",
                    severity=SafetySeverity.WARNING,
                    message="duplicate active strategy task pattern detected",
                    details={"group": key, "task_ids": ids},
                )
            )

    def _check_market_data_staleness(
        self, issues: list[LiveSafetyIssue], checks: dict, now: datetime
    ) -> None:
        symbols = self._tracked_symbols()
        stale = []
        missing = []
        for symbol in symbols:
            bars = self.store.list_price_bars(symbol, limit=1)
            if not bars:
                missing.append(symbol)
                continue
            latest = self._aware(bars[-1].timestamp)
            age_seconds = (now - latest).total_seconds()
            if age_seconds > self.config.max_market_data_age_seconds:
                stale.append({"symbol": symbol, "age_seconds": age_seconds})
        checks["tracked_symbol_count"] = len(symbols)
        checks["missing_market_data_count"] = len(missing)
        checks["stale_market_data_count"] = len(stale)
        for symbol in missing:
            issues.append(
                LiveSafetyIssue(
                    code="missing_market_data",
                    severity=SafetySeverity.WARNING,
                    message="tracked symbol has no stored market data",
                    details={"symbol": symbol},
                )
            )
        for item in stale:
            issues.append(
                LiveSafetyIssue(
                    code="stale_market_data",
                    severity=SafetySeverity.WARNING,
                    message="tracked symbol market data is stale",
                    details=item,
                )
            )

    def _check_submitted_orders(
        self, issues: list[LiveSafetyIssue], checks: dict, now: datetime
    ) -> None:
        submitted = self.store.list_proposals(
            status=ProposalStatus.SUBMITTED.value, limit=10_000
        )
        missing_snapshots = []
        old_orders = []
        for proposal in submitted:
            broker_order_id = (
                proposal.execution.broker_order_id if proposal.execution else None
            )
            if not broker_order_id or not self.store.get_broker_order(broker_order_id):
                missing_snapshots.append(proposal.id)
            age_seconds = (now - self._aware(proposal.updated_at)).total_seconds()
            if age_seconds > self.config.max_submitted_order_age_seconds:
                old_orders.append(
                    {"proposal_id": proposal.id, "age_seconds": age_seconds}
                )
        checks["submitted_order_count"] = len(submitted)
        checks["missing_reconciliation_snapshot_count"] = len(missing_snapshots)
        for proposal_id in missing_snapshots:
            issues.append(
                LiveSafetyIssue(
                    code="missing_reconciliation_snapshot",
                    severity=SafetySeverity.WARNING,
                    message="submitted proposal has no broker reconciliation snapshot",
                    details={"proposal_id": proposal_id},
                )
            )
        for item in old_orders:
            issues.append(
                LiveSafetyIssue(
                    code="old_submitted_order",
                    severity=SafetySeverity.WARNING,
                    message="submitted proposal has not reached a terminal state within configured age",
                    details=item,
                )
            )

    async def _check_position_consistency(
        self, issues: list[LiveSafetyIssue], checks: dict
    ) -> None:
        local = {
            position.symbol.upper(): position.quantity
            for position in self.store.list_positions()
        }
        broker_positions = await self.broker.get_positions()
        broker = {
            position.symbol.upper(): position.quantity for position in broker_positions
        }
        mismatches = []
        for symbol in sorted(set(local) | set(broker)):
            local_quantity = local.get(symbol, 0.0)
            broker_quantity = broker.get(symbol, 0.0)
            if (
                abs(local_quantity - broker_quantity)
                > self.config.position_quantity_tolerance
            ):
                mismatches.append(
                    {
                        "symbol": symbol,
                        "local_quantity": local_quantity,
                        "broker_quantity": broker_quantity,
                    }
                )
        from ..strategies.sleeves import book

        ledger = book(self.store)
        for symbol in set(ledger.positions) | set(broker):
            if abs(
                ledger.total(symbol) - broker.get(symbol, 0)
            ) > self.config.position_quantity_tolerance and not any(
                m["symbol"] == symbol for m in mismatches
            ):
                mismatches.append(
                    {
                        "symbol": symbol,
                        "sleeve_quantity": ledger.total(symbol),
                        "broker_quantity": broker.get(symbol, 0),
                    }
                )
        checks["position_mismatch_count"] = len(mismatches)
        if mismatches:
            HaltGuard(self.store).halt(
                "live_safety",
                "position_mismatch: " + ", ".join(m["symbol"] for m in mismatches),
            )
        for mismatch in mismatches:
            issues.append(
                LiveSafetyIssue(
                    code="position_mismatch",
                    severity=SafetySeverity.ERROR,
                    message="local position does not match broker-observed position",
                    details=mismatch,
                )
            )

    async def _check_unknown_agent_orders(
        self, issues: list[LiveSafetyIssue], checks: dict
    ) -> None:
        from ..broker.oversight import BrokerOversightService, OversightConfig

        unknown = await BrokerOversightService(
            self.store, self.broker, OversightConfig.from_env()
        ).unknown_agent_orders()
        checks["unknown_agent_order_count"] = None if unknown is None else len(unknown)
        if unknown:
            HaltGuard(self.store).halt("live_safety", "unknown_agent_orders")
            issues.append(unknown_orders_issue(unknown))

    def _tracked_symbols(self) -> list[str]:
        symbols = {position.symbol.upper() for position in self.store.list_positions()}
        symbols.update(
            proposal.symbol.upper()
            for proposal in self.store.list_proposals(limit=10_000)
        )
        symbols.update(
            record.symbol.upper()
            for record in self.store.list_observations(limit=10_000)
        )
        return sorted(symbol for symbol in symbols if symbol)

    def _aware(self, value: datetime) -> datetime:
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def unknown_orders_issue(unknown):
    return LiveSafetyIssue(
        code="unknown_agent_orders",
        severity=SafetySeverity.ERROR,
        message="the broker has agent-initiated orders that no proposal accounts for",
        details={"orders": unknown[:20]},
    )
