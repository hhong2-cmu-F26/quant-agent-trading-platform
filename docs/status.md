# Status: what's built and what's missing

As of `main` at `d5d0832` (2026-12-06), after PRs #1–#11. The plan this tracks is
[tradingagents-improvement-plan.md](tradingagents-improvement-plan.md); the older
build plans are [execution-plan.md](execution-plan.md) and
[step-by-step-implementation-plan.md](step-by-step-implementation-plan.md).

547 API tests pass offline (one Bedrock test is skipped without `langchain_aws`).
The web dashboard type-checks.

## Built

| Area | What exists | PR |
|---|---|---|
| Foundation | Agent registry, tasks and messages; durable worker; proposal state machine; risk, protection, broker and policy reviews; reconciliation; audit log; SQLite store | before #1 |
| Quant core | Bar storage and quality checks, features, long momentum strategy, paper replay, backtests, strategy scorecards, parameter snapshots with approval, observations, live safety check, daily review | before #1 |
| Prerequisites | Python 3.11+, research dependencies, `integration` test marker, fixed pytest temp dir | #1 |
| A. Data layer | Point-in-time rules, vendor router, Yahoo bars, `market_data.ingest_bars` | #2 |
| B. LLM layer | Provider settings, chat model factory, typed decision schemas, rating parser with `REVIEW` fallback, scripted model for offline tests | #3 |
| C. Research graph | Analysts, bull/bear debate, trader, risk debate, portfolio manager; tools read the store first; portfolio context from broker-synced state; `research.analyze` saves each run | #4 |
| D. Decision bridge | Rating → BUY/SELL proposal table; deterministic sizing; trader stop becomes a protection plan; `research.propose` | #5 |
| E. Orchestrator | `pipeline.run_cycle`, decision settlement with reflections fed into later runs, scheduler (pre-open cycle, post-close settle and review), AI Desk tab | #6 |
| F. Evaluation | `research.backtest` over a date grid, per-rating hit rate and alpha, LLM and momentum scorecards side by side | #7 |
| G. Live readiness | MCP Streamable HTTP (sessions, SSE, OAuth refresh), paper broker, API token on state-changing requests, auto-submit off for a live broker, daily token budget and per-run time limit, dry-run drill runbook | #8 |
| H. Upstream parity | SEC EDGAR, FRED, Polymarket, Alpha Vantage, sentiment analyst (news, StockTwits, Reddit), checkpoint resume, per-exchange benchmarks, Google/Azure/Bedrock/OpenAI-compatible providers, markdown reports and research CLI | #9 |
| Robinhood sign-in | `python -m trading_platform_api.mcp_login` (OAuth with PKCE, saved refresh token), gateway matched to the live tools, `mcp_check` | #10 |
| I. Robinhood features | Exit orders held at Robinhood (take-profit + stop, one cancels the other); stale approvals declined; unknown agent orders block live safety; realized P&L by strategy on the scorecard; Robinhood bars, index values and research tools with point-in-time filtering; Broker tab | #11 |

## Missing

### Not verified against the real broker

- **No real order has been placed through the platform.** The Robinhood
  agent account is unfunded, so only reads and simulated reviews have run.
  The reply shapes of `place_equity_order` and `place_advanced_order` are
  inferred from the server's guide text.
- **Approvals, exit orders and closed-trade history** were all empty on the
  account. Their parsing follows the documentation, not real replies.
- **The dry-run drill has not been run.** [dry-run-drill.md](dry-run-drill.md)
  asks for ten trading days of paper cycles with no safety-check errors, then
  a week of manual small live orders, before auto-submit is considered.

### Plan items not done

- **Research settings under parameter approval** (Phase F). Models, debate
  rounds, analyst set and the rating → size map come from env settings. They
  don't go through the propose/approve flow that momentum parameters use.
- **Fundamentals and news ingestion tasks** (Phase A). The plan named
  `market_data.ingest_fundamentals` and `market_data.ingest_news` with
  `fundamental_snapshots` and `news_items` tables. Agents fetch these live
  through point-in-time tools instead; nothing stores them.
- **Daily review placeholders.** `realized_pnl` and `costs` in the daily
  review's trade summary are still `None`. Realized results from the broker
  (Phase I) and LLM token costs exist but aren't fed in.

### Hardening (step 13 of the original plan)

- **No CI.** The repository has no GitHub Actions workflow, so PRs merge with
  no checks.
- **No deployment.** No Dockerfile, compose file or process manager config for
  the API, worker and dashboard.
- **Secrets** are read from env vars and the Robinhood refresh token sits in a
  file under the user's home folder (`chmod 600`). There's no vault or OS
  keychain.
- **External scheduler.** The scheduler runs inside the worker process, so a
  stopped worker misses its cycles.

### Left out on purpose

- Options, crypto, extended-hours and dollar-amount orders: each needs its own
  risk rules.
- Robinhood banking and credit-card tools: no trading use.
- TradingAgents' CLI and i18n: the dashboard and the research CLI cover this.
