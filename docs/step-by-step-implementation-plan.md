# Step-By-Step Implementation Plan

## Completed Foundation

1. Agent OS
   - Agent registration, heartbeat, task/message queues, durable worker loop.

2. Safe Order Flow
   - Proposal creation, risk review, broker review, execution policy, submit, cancel, audit trail.

3. Robinhood Boundary
   - Account, portfolio, quotes, tradability, order review, place, cancel, and broker order sync interfaces.

4. Quant Core
   - Market bars, data quality, features, momentum strategy, paper replay, backtests, strategy scoring.

5. Operator Dashboard
   - Account, tasks, orders, broker orders, backtests, scores, audit, worker controls, broker sync controls.

## Completed Prompt-Derived Step

6. Observation Registry
   - Add durable observation records for candidate rules/signals that must not enter live trading directly.
   - Add APIs to record, list, fetch, and update observations.
   - Add worker tasks for `observation.record` and `observation.update`.
   - Add dashboard visibility for observation count and queue.

7. Live Safety Check Service
   - Check pending/running worker counts, duplicate strategy task patterns, stale market data, account availability, broker/local position mismatch, submitted-order age, and missing reconciliation snapshots.
   - Add `live.safety_check` worker task and dashboard panel.

8. Protection Order Abstraction
   - Model required protection behavior per broker/asset class.
   - For equities, begin with policy annotations and sell-side exit checks.
   - For future crypto/perps, map to stop loss, take profit, reduceOnly, and funding filters.

9. Daily Review Report
   - Generate account summary, realized/unrealized PnL placeholders, trade counts, costs, drawdown, current risk, anomalies, and next observation focus.
   - Add durable report records and dashboard report view.

10. Backtest Expansion
   - Add grouped performance by timeframe, trigger kind, risk level, and market regime.
   - Add out-of-sample scoring metadata.

11. Parameter Governance
   - Add strategy parameter snapshots and change proposals.
   - Require explicit approval before live parameter changes.

12. Production Transport
   - Wire the Robinhood MCP transport behind `RobinhoodMCPGateway`.
   - Keep mock gateway as the default local adapter.

## Next Steps

13. Hardening
   - Add production deployment manifests, secret management, and external scheduler setup.
   - Add deeper live-trading dry-run drills before enabling broker placement.
