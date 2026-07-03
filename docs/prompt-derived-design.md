# Prompt-Derived Trading System Design

Source: `自动量化交易程序提示词文档.docx`

The source document describes a crypto U-margined futures trading system. This repo targets a Robinhood agentic trading platform, so the requirements are adapted as platform guardrails rather than copied as exchange-specific implementation details.

## Operating Guardrails

- Do not change live strategy parameters unless explicitly approved.
- Keep backtest conclusions separate from live execution rules.
- Prefer observation records for uncertain rules before promotion to live trading.
- Every live execution path must preserve safety: no duplicate strategy instances, no duplicate entries, no orphan positions, broker/local consistency, and traceable logs.
- Every code change should be explainable by affected layer, changed files, changed functions, risk impact, validation method, and rollback path.

## Six-Layer Architecture

1. Data Layer
   - Market bars, quotes, tradability, account state, positions, broker orders, fills, fees, and trading rules.
   - Requirements: timestamp alignment, quality checks, stale-data detection, durable storage.

2. Signal Layer
   - Feature generation, candidate signal creation, signal quality, priority, timeframe, duplicate suppression, validity windows.
   - Current implementation: deterministic feature snapshots and long-only momentum proposals.

3. Position Layer
   - Position sizing from account equity, buying power, signal quality, portfolio limits, max holdings, and same-symbol duplicate controls.
   - Current implementation: account-aware risk checks and concentration limits.

4. Execution Layer
   - Broker review, order placement, cancellation, status confirmation, and local state writeback.
   - Current implementation: Robinhood gateway boundary with review/place/cancel and broker order sync.

5. Risk Layer
   - Stop/protection checks, duplicate instance protection, orphan-position checks, broker/local reconciliation, funding/slippage/staleness filters, and signal-expiry rejection.
   - Current implementation: deterministic risk engine, execution policy, portfolio sync, order reconciliation.

6. Monitoring And Review Layer
   - Audit logs, daily reports, closed-trade follow-up, performance by timeframe/pattern/risk, live safety checks, and observation registry.
   - Current implementation: audit log, dashboard, backtest records, strategy scores, observation records.

## Prompt Sets Mapped To Modules

- Program control prompt: repository guardrails, execution plan, change discipline, rollback notes.
- Functional description prompt: market data, signal, position, execution, risk, logging, replay, observation registry.
- Architecture prompt: six-layer design above.
- Backtest prompt: backtest engine, scoring, sample/out-of-sample expansion, grouped stats.
- Live check prompt: portfolio sync, broker order sync, orphan-position checks, protection-order checks, duplicate-worker checks.
- Daily review prompt: future reporting module for account PnL, costs, trade stats, grouped performance, post-exit tracking, and safety anomalies.

## Adaptation Notes

- The DOCX references crypto futures, margin, funding fees, reduceOnly, and protection orders. Robinhood equities do not map one-to-one to all of these. In this repo, those become broker capability abstractions and risk checks that can later be specialized by asset class.
- The current implementation intentionally keeps LLM agents away from final live authority. Agents may research, propose, observe, and explain; deterministic services perform risk, policy, broker review, and reconciliation.
