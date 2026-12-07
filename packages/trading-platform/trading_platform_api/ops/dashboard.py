"""The dashboard's summary of the platform's current state."""

from __future__ import annotations

from typing import Any

from ..core.store import Repository


def dashboard_summary(store: Repository) -> dict[str, Any]:
    """Counts of agents, tasks, proposals, backtests, observations and open positions."""
    pending_tasks = store.list_tasks(status="pending", limit=1_000)
    running_tasks = store.list_tasks(status="running", limit=1_000)
    proposals = store.list_proposals(limit=1_000)
    positions = store.list_positions()
    return {
        "account": store.get_account_state(),
        "agent_count": len(store.list_agents()),
        "pending_task_count": len(pending_tasks),
        "running_task_count": len(running_tasks),
        "proposal_count": len(proposals),
        "backtest_count": len(store.list_backtests(limit=1_000)),
        "observation_count": len(store.list_observations(limit=1_000)),
        "open_position_count": len(
            [position for position in positions if abs(position.quantity) > 1e-12]
        ),
        "recent_proposals": proposals[:10],
        "positions": positions,
    }
