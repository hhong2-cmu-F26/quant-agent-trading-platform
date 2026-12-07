# Status: what's built and what's missing

As of `main` at `3a6df66` (2026-12-06), after PRs #1–#23, plus the review fixes
in PR #25 (open). The plan this tracks is
[tradingagents-improvement-plan.md](tradingagents-improvement-plan.md); the older
build plans are [execution-plan.md](execution-plan.md) and
[step-by-step-implementation-plan.md](step-by-step-implementation-plan.md).

CI runs on every PR: format, lint, pylint, the offline API tests, the
dashboard type-check and build, and the compose check. On the PR #25 branch
686 tests pass locally (one test is skipped on Windows, and one Bedrock test is
skipped without `langchain_aws`).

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
| Review fixes | Exits rechecked after partial fills, research replays reported without synthetic portfolio rankings, consistent price basis for ingested bars | #12 |
| CI | GitHub Actions: ruff format and lint, Pylint errors, offline tests with a dashboard build, TypeScript checks | #13 |
| J. Closing the gaps | Research settings under parameter approval; stored news and fundamentals read point-in-time; daily review with realized gain and LLM costs; NYSE holidays and `worker_service --tick` for an outside scheduler; refresh token in the OS keychain; Dockerfiles and compose; compose check in CI | #14 |
| K.1 Evidence gate | Tool results kept as numbered evidence; the Portfolio Manager's claims cite it; code checks every figure against its evidence and the bridge holds a decision that fails; shown on the AI Desk and in reports | #15 |
| K.2 Golden evals | Cases mined from settled decisions and realized broker trades, with the stored data the agents saw copied in; operator approval; `research.eval` replays the set from that data only; research setting changes need an eval to be approved; Evals tab with case-by-case comparison | #18 |
| K.3 Triage agent | Failed tasks, safety errors, reconciliation mismatches, broker rejections and unknown agent orders open incidents that a read-only agent diagnoses with cited, checked evidence; the operator confirms the cause; confirmed incidents become replayable triage cases; Triage tab | #19 |
| K.4 Ask the desk | A read-only chat that answers questions about what the platform did from stored research runs, proposals, broker orders, outcomes and the audit log; its claims cite evidence and are checked like the Portfolio Manager's; Ask tab | #20 |
| K.4 Dynamic specialists | `analyst_selection: dynamic` lets a quick-model planner narrow the approved analysts and tool rounds per symbol and day; recorded on each run and shown on the AI Desk; approval needs its golden-set eval to beat the fixed graph's | #21 (reached `main` through #23) |
| Review of PRs #1–#21 | Paper book locked across processes, no fills on a bar already known when the order was placed, no sells past the shares held; blocked exits retried and shares left after a partial sell protected again; backtest lessons kept inside their backtest and backtest runs never proposed; token budget counted by market date; scheduler errors and bad closed dates no longer stop the worker, and a pre-open cycle is skipped after the close; dynamic selection must match the fixed graph's directional calls on fully scored evals; runs sharing a checkpoint thread take turns; MCP credentials written owner-only | #25 (open) |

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

### Not verified in this environment

- **The Docker images haven't been built.** The Docker daemon wasn't running
  here. The compose file validates, and the dashboard's production build
  passes locally, but `docker compose up --build` is untested.
- **The OS keychain** is tested with a stand-in. `keyring` itself isn't
  installed in the project's environment, so no real keychain has been written.

### Known limits

- **The evidence gate hasn't run against a live model.** Tests use a scripted
  model. A real model may cite less than the default 80% or restate figures in
  forms the checker doesn't recognise, holding more decisions than it should.
  Watch the cited share on the AI Desk during the dry-run drill before relying on it.
- **The gate checks figures, not reasoning.** A claim with correct numbers and a
  wrong conclusion passes; K.2's evals are what measure the conclusions.
- **The golden set starts empty.** Cases come only from decisions settled or
  closed on this platform, so evals mean little until enough have accumulated
  and been approved. A replay is only as fixed as the model: the inputs are the
  same each time, but a live model at a non-zero temperature can still answer
  differently.
- **Replays see less than live runs.** They read the copied bars, news and
  fundamentals only; tools backed by other vendors (global news, statements,
  StockTwits, Reddit, FRED, Polymarket, Robinhood) report "unavailable".
- **Triage has only run against a scripted model.** A live model may call more
  tools than the six rounds allow, or name a cause the evidence doesn't settle;
  check its confidence and evidence before acting. Each new incident costs one
  diagnosis unless `TRADING_PLATFORM_TRIAGE_AUTO=false`.
- **The desk has only run against a scripted model.** With the scripted
  provider it returns no answer. A live model may stop after six tool rounds
  before it finds the record a question is about; read the evidence check before
  trusting an answer.
- **Dynamic analyst selection has not been shown to beat the fixed graph.** It
  stays off until a live-model eval on the golden set beats the fixed one.
- **Triage replays are partial.** They serve the tool results the original
  diagnosis recorded; a call it didn't make returns "unavailable".
- **Evals share the daily token budget.** A replay is a real model run, so its
  tokens count against `TRADING_PLATFORM_LLM_DAILY_TOKEN_BUDGET`. A large eval
  run early in the day can leave too little for the scheduled cycle. The budget
  day is the New York market date (from PR #25).
- **Concurrent runs can overshoot the budget together.** Each run reads the
  day's spend once when it starts, so two runs started near the limit can both
  go ahead. `tokens_spent_today` also scans at most the newest 10,000 runs.

- **Duplicate key in the Live Safety table.** Two issues with the same code and
  message share a React key, so the dashboard shows a "1 Issue" warning in
  development. React may then drop or repeat one of those rows on re-render.

- **Fundamentals history starts now.** Stored snapshots exist only from the day
  ingestion first runs; dates before that still get the live answer withheld.
- **Early closes** (the day after Thanksgiving, Christmas Eve) aren't modelled;
  the scheduler's times fall before them, so nothing is missed.
- **The LLM cost** in the daily review uses one blended rate per million tokens,
  not each model's input and output prices.
- **Secrets inside containers** stay in the mounted credentials file; the
  keychain option doesn't reach into containers.

### Planned next

- **Phase K.4 entity graph**: the last K.4 item. The desk and dynamic
  specialists are built.
- **Findings left from the review of PRs #1–#21** (listed in PR #25):
  - Dotted US share-class tickers can match a foreign benchmark suffix.
  - Evidence doesn't record the arguments of a tool called positionally.
  - The eval's per-rating `mean_alpha` is the raw outcome return, not alpha.
  - CI tests on Python 3.13 only, though the code targets 3.11.
  - The desk and triage tools don't tell the model when a scan limit cut off
    the records they searched.
  - Text from outside the platform (vendor and broker errors) reaches the triage
    model unlabelled.

### Left out on purpose

- Options, crypto, extended-hours and dollar-amount orders: each needs its own
  risk rules.
- Robinhood banking and credit-card tools: no trading use.
- TradingAgents' CLI and i18n: the dashboard and the research CLI cover this.
