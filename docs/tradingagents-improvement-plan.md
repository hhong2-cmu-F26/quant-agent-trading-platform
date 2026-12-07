# Improvement Plan: Borrowing From TradingAgents

Baseline: this repo at `fdded0a` (deterministic trading core, 71 passing tests).
Source: `D:/TradingAgents` at `8b22d43` (TradingAgents v0.5.2, Apache-2.0).

## 1. Where we start

This platform already has the parts TradingAgents does not have: a durable
order state machine, deterministic risk and execution gates, a broker
boundary, reconciliation, an audit log, a worker, and a dashboard.

It is missing the parts TradingAgents is built around:

| Gap in this repo | What TradingAgents has |
|---|---|
| No LLM anywhere; "agents" are only database rows | Multi-provider LLM clients plus a LangGraph multi-agent graph |
| One rule-based strategy (long momentum) | Analyst team, bull/bear debate, trader, risk debate, portfolio manager |
| Free-text rationale only | Typed outputs (`PortfolioDecision`, `TraderProposal`) with a `REVIEW` fallback |
| Price bars have to be posted by hand | Vendor router (Yahoo, Alpha Vantage, SEC EDGAR, FRED) with point-in-time guards |
| Nothing learns from past results | Memory log, settlement against a benchmark, reflections fed into the next run |
| Backtests only cover the rule strategy | A backtest of the LLM's decisions (rating alpha by date grid) |

TradingAgents stops at a rating. It has no orders, broker, risk limits or
reconciliation. The two projects fit together: **TradingAgents becomes the
research and decision layer, and this repo stays the execution authority.**

## 2. The rule that doesn't change

> The LLM proposes, explains and rates. Deterministic code sizes, gates,
> submits and reconciles.

Concretely:

- An LLM decision becomes an `OrderProposalCreate`. It does not become a broker call.
- Quantity comes from a deterministic sizing function bounded by `RiskLimits`.
  The trader's `position_sizing` text is recorded as advisory only.
- The trader's `stop_loss` becomes a `ProtectionPlan`, which `ProtectionService` validates.
- A `REVIEW` rating, a missing rating or a failed LLM call produces no proposal
  and an audit event.
- `ExecutionPolicyConfig.allow_auto_submit` stays `False` until the paper and
  dry-run drills in Phase 6 pass.

## 3. What to borrow, adapt or skip

### Borrow (lightly adapted, keep attribution)

| TradingAgents module | Destination here | Adaptation |
|---|---|---|
| `llm_clients/` (factory, anthropic/openai/google clients, capabilities, validators) | `trading_platform_api/research/llm/` | Default to Claude: `claude-opus-5-5` for deep thinking, `claude-sonnet-5-5` for quick thinking. Read keys only from env. |
| `agents/schemas.py`, `structured.py`, `rating.py` | `research/schemas.py` etc. | Keep the 5-tier rating and `REVIEW`. Add `symbol`, `run_id`, `as_of` fields. |
| `agents/analysts/*`, `researchers/*`, `trader/`, `risk_mgmt/*`, `managers/*` | `research/agents/` | Prompts unchanged at first. Drop i18n. Replace the portfolio context source (below). |
| `graph/setup.py`, `conditional_logic.py`, `propagation.py`, `analyst_execution.py` | `research/graph.py` | Keep the analyst subgraphs, tool-round cap and full path maps. |
| `graph/checkpointer.py` | `research/checkpoint.py` | SQLite checkpoints in `data/cache/checkpoints/`, so a crashed run can resume. |
| `dataflows/date_window.py`, `symbols.py`, `errors.py` | `market_data/` | These are the point-in-time rules. Required for honest backtests. |
| `dataflows/router.py` + `vendors/yahoo/*`, `sec_edgar.py`, `fred.py`, `alpha_vantage/*` | `market_data/vendors/` | Every OHLCV fetch also writes to `price_bars` and runs `DataQualityChecker`. |
| `portfolio.py` (`PortfolioContext`) | `research/portfolio_context.py` | Built from the store's broker-synced `AccountState` and positions, never from a JSON file. |
| `memory/settlement.py`, `reflection.py` | `research/memory.py` | Store entries in a SQLite `decision_memory` table instead of markdown. Settle using `price_bars`. |
| `backtest.py` (`iter_grid`, rating scorecard) | `research/backtest.py` | Persist results as `BacktestRecord`s so `scoring.py` ranks them next to the momentum strategy. |

### Skip, at least for now

- `cli/` (typer/rich): the dashboard and API cover this.
- `post_screen.py`: sends social posts to a third-party API (TypeSafe).
- `vendors/reddit.py`, `stocktwits.py`, `polymarket.py`: noisy and rate-limited.
  Bring them back once the sentiment analyst has proven useful.
- Crypto asset mode: the Robinhood equity gateway only trades equities.
- i18n/language instructions.
- `memory/log.py` markdown format (replaced by a table; the idempotency rule of
  one entry per ticker and date is kept).

### Vendor or depend?

Vendor a slimmed copy. Don't `pip install tradingagents`. Reasons:

- The analysts' tools are wired to TradingAgents' own data layer through
  `InjectedState`. We need them to read our store first, so the code changes.
- The package pulls in its CLI dependencies.
- We need our own state fields (`proposal_id`, `account_snapshot_id`).

Keep `third_party/TRADINGAGENTS_LICENSE` and an upstream note (commit `8b22d43`),
and mark each copied file with a header naming its source path. That satisfies
Apache-2.0 §4 and makes later upstream diffs easy.

## 4. Prerequisites

1. **Python 3.11+.** TradingAgents uses `datetime.UTC` and `StrEnum`; this
   machine runs 3.10.11. Upgrade the venv and the CI image first.
2. New dependencies in `packages/trading-platform/pyproject.toml`: `langgraph`,
   `langgraph-checkpoint-sqlite`, `langchain-core`, `langchain-anthropic`
   (optionally `langchain-openai` / `langchain-google-genai`), `pandas`,
   `yfinance`, `stockstats`, `requests`, `python-dotenv`.
3. Add a pytest marker `integration` so tests that hit real LLMs and data
   vendors are skipped by default (the same convention TradingAgents uses).
4. Fix test temp dirs: set `--basetemp` in `pytest.ini` so the SQLite tests
   don't fail on a locked `%TEMP%\pytest-of-*` directory.

## 5. Phased plan

Each phase ends with tests and a dashboard surface, like the earlier phases.

### Phase A: Data layer (from `dataflows/`)

- Port `date_window`, `symbols`, `errors`, `router`, and the Yahoo OHLCV vendor.
- New worker task `market_data.ingest_bars {symbols, start, end}`: fetch from
  the vendor, normalize to `PriceBar`, save, run the quality check, record
  issues in the audit log.
- New worker task `market_data.ingest_fundamentals` (SEC EDGAR/Yahoo) and
  `market_data.ingest_news` (Yahoo/Alpha Vantage), stored as dated documents in
  new tables `fundamental_snapshots` and `news_items`, each with `published_at`
  and `fetched_at`.
- Point-in-time rule: every read takes an `as_of` and never returns rows dated
  after it. Port `test_*_lookahead.py` and `test_tool_date_enforcement.py` as
  the acceptance tests.

**Done when:** the momentum task runs from auto-ingested bars, and the lookahead
tests pass.

### Phase B: LLM layer and structured outputs

- Port `llm_clients/` with only the Anthropic client required. Others are optional.
- Port `schemas.py`, `structured.py`, `rating.py`.
- Config: `TRADING_PLATFORM_LLM_PROVIDER`, `..._DEEP_MODEL`, `..._QUICK_MODEL`,
  `..._LLM_MAX_TOKENS`, `..._LLM_DAILY_BUDGET_USD`.
- Write a fake chat model for tests that returns scripted structured outputs,
  so the graph tests run offline and deterministically.

**Done when:** `invoke_structured` returns a `PortfolioDecision` from the fake
model, and a bad output becomes `REVIEW`.

### Phase C: Research graph as a durable agent task

- Port the analysts, researchers, trader, risk debaters, managers and graph setup.
- Change the analysts' tools so they read **our store first** (bars, fundamentals,
  news as of the trade date), with a live vendor fetch only as a fallback that
  also writes to the store.
- `PortfolioContext` is built from `store.get_account_state()` and positions.
- New tables: `research_runs` (id, symbol, trade_date, models, status, reports
  for each analyst, debate transcripts, trader proposal, PM decision, rating,
  token and cost totals, error) and `decision_memory`.
- New worker task `research.analyze {symbol, trade_date?, analysts?}`. It runs
  the graph with the checkpointer, persists the `research_run`, audits
  `research_run_completed` with the rating, and **creates no order**.
- Agent rows get real meaning: register one agent per role
  (`market_analyst`, `trader`, `portfolio_manager`, ...) so audit events
  attribute each step to a role.

**Done when:** an end-to-end graph test passes on the fake model (port
`test_graph_end_to_end.py` and `test_risk_router_path_map.py`).

### Phase D: Decision → proposal bridge (new code, the important part)

New module `research/bridge.py`, called by worker task `research.propose`:

| PM rating | Holding now? | Result |
|---|---|---|
| Buy | any | BUY proposal, full target size |
| Overweight | any | BUY proposal, half target size |
| Hold | any | no proposal |
| Underweight | yes | SELL proposal, half the position |
| Sell | yes | SELL proposal, whole position |
| Underweight / Sell | no | no proposal (long-only) |
| REVIEW | any | no proposal; operator message |

- Size = `min(target_notional[rating], RiskLimits.max_order_notional, buying_power)`,
  divided by a limit price computed from the latest stored quote plus
  `limit_price_buffer_pct`. LLM text never sets quantity.
- The trader's `entry_price` is used only if it's within X% of the last quote.
  Otherwise the quote is used and the discrepancy is audited.
- The trader's `stop_loss` becomes a `ProtectionPlan`. A BUY without a valid
  stop gets the default `max_loss_pct` from config.
- `rationale` = the PM's executive summary plus `research_run_id`, so the
  dashboard can open the full debate behind each proposal.
- This also fills the baseline's "no sells" gap: rating-driven exits.

**Done when:** a table test covers every row above, and the bridge's proposals
pass through the existing risk, protection and policy reviews unchanged.

### Phase E: Pipeline orchestrator and scheduler

The baseline has no loop. Add one:

- Worker task `pipeline.run_cycle {watchlist}`:
  1. `live.safety_check`. Abort the cycle on any blocking issue.
  2. `portfolio.sync`
  3. `market_data.ingest_*` for the watchlist
  4. `research.analyze` for each symbol (bounded concurrency, budget check)
  5. `research.propose`
  6. For each proposal: risk review → protection review → broker review → policy review
  7. Stop at `approved_for_execution` unless auto-submit is enabled
  8. `broker.reconcile_submitted`
- New worker task `research.settle_decisions`: settle pending `decision_memory`
  rows whose holding window has passed (alpha vs SPY from `price_bars`), and
  write a reflection with the quick model.
- Scheduler: a small `scheduler.py` that queues `pipeline.run_cycle` before the
  open and `research.settle_decisions` plus `daily_review.generate` after the
  close, using exchange-calendar days. It runs inside `worker_service`, behind a flag.
- Past lessons (`decision_memory.reflection` known as of the trade date) are
  injected into the PM prompt, as `get_past_context` does upstream.

**Done when:** one `--max-iterations 1` worker run takes a watchlist from no
data to reviewed proposals against the mock broker.

### Phase F: Evaluation (from `backtest.py`)

- `research.backtest {symbols, start, end, every_n_days}` runs the graph on a
  date grid using point-in-time data only, settles each decision, and stores a
  `BacktestRecord` with `strategy_id="llm_multi_agent_v1"`.
- Extend `scoring.py` with rating hit rate, mean alpha per rating, and cost per
  decision. Rank the LLM strategy next to `long_momentum_v1`.
- Parameter governance covers the new knobs (models, debate rounds, analyst
  set, rating→size map) through the existing propose/approve flow.

**Done when:** the dashboard shows LLM and momentum scorecards side by side.

### Phase G: Before any live order (closes the remaining baseline gaps)

These aren't in TradingAgents but block live use:

- Robinhood MCP transport: add the `initialize` handshake, the
  `Mcp-Session-Id` header, SSE response parsing and OAuth token refresh, then
  verify the tool names against the real server.
- A paper broker: a `PaperGateway` that fills limit orders against stored bars,
  so Phase E cycles produce realistic positions.
- API authentication on mutating endpoints, and secrets kept in env or a vault,
  never in the database.
- LLM safety: per-day token and cost cap, per-run timeout, and every prompt and
  response stored (hashed in audit, full text in `research_runs`).
- A dry-run drill: 2+ weeks of daily paper cycles with zero safety-check
  blockers before `allow_auto_submit` is even considered.

### Phase I: Robinhood MCP features (after G; checked against robinhood-trading 1.21.1)

The adapter used 9 of the server's ~100 tools. This phase adds the ones that make
existing orders safer, score strategies on real fills, and feed the research
agents. The rule from section 2 still holds: the server's tools are data and
order endpoints; deterministic code decides what to send.

**I.1 Safety for the orders already placed**

- **Stop-losses held at Robinhood.** When a buy proposal with a protection plan
  fills, place a one-cancels-the-other (OCO) sell for the filled quantity
  (`review_advanced_order`, then `place_advanced_order` with `ref_id`). Code
  checks Robinhood's OCO rules first: whole shares, take-profit above stop,
  each at least 0.25% from market and $0.10 apart. A plan without a take-profit
  gets one at the same distance above entry as the stop is below (1:1). Any
  review alert blocks it. A sell proposal cancels the symbol's OCO first
  (`cancel_advanced_order`), and the sync marks a filled leg.
- **Pending approvals.** List the orders waiting for the customer in the
  Robinhood app (`get_trade_approvals`) and whether approvals are on
  (`get_trade_approval_setting`). A worker task declines approvals older than a
  configured age (`decline_trade_approval`), so a stale order can't execute at a
  price the platform no longer wants.
- **Complete order sync.** List agent-initiated orders since a date
  (`get_equity_orders`, every page) and flag any that no proposal accounts for,
  as a live-safety blocker.

**I.2 Real results for the scorecard**

- Pull realized P&L (`get_realized_pnl`) and per-trade history
  (`get_pnl_trade_history`). Attribute trades to strategies through the
  proposals they filled, and add realized gain, trade count and win rate to the
  scorecard next to the backtest numbers. Broker figures are reported, not
  scored, until enough trades exist.

**I.3 Research data from Robinhood**

- **Prices.** `get_equity_historicals` becomes an OHLCV vendor in the router
  (`TRADING_PLATFORM_OHLCV_VENDORS`), and `get_index_historicals` supplies index
  benchmarks (SPX).
- **Agent tools.** Earnings history with EPS surprises (`get_earnings_results`),
  reported financials (`get_financials`), analyst ratings and price targets
  (`get_equity_analyst_ratings`), today's fundamentals
  (`get_equity_fundamentals`), technical indicators
  (`get_equity_technical_indicators`) and politician trades
  (`get_politician_trades`).
- **Point-in-time rules.** Indicators and bars stop at the as-of date. Earnings
  show actual EPS only for reports on or before it. Financials show only
  periods that ended 45 days (quarterly) or 90 days (annual) before it.
  Politician trades are filtered by disclosure date. Analyst ratings and today's
  fundamentals exist only live, so they are withheld for past dates.

**Not in this phase:** options, crypto, extended-hours and dollar-amount orders
(each needs its own risk rules), and the banking and credit-card tools (no
trading use).

**Done when:** a filled paper or mock buy gets a broker-side OCO, stale
approvals are declined by the worker, unknown agent orders block live safety,
the scorecard shows broker-realized results, and a research run can call the
Robinhood tools with point-in-time filtering.

### Phase J: Closing the gaps (after I; see [status.md](status.md))

What [status.md](status.md) lists as missing and can be built without placing a
real order. Running the dry-run drill and verifying real order replies stay with
the operator.

- **Research settings under approval.** The research strategy
  (`llm_multi_agent_v1`) gets an allowed set of parameters: models, analyst set,
  debate, risk and tool rounds, and the bridge's sizing and stop settings. A
  change goes through propose/approve like the momentum parameters. Unknown
  keys and out-of-range values are rejected. Each research run and bridge plan
  uses the active snapshot and records its id. An active snapshot can't be
  created by hand for this strategy; it has to be approved.
- **Stored fundamentals and news.** Worker tasks `market_data.ingest_fundamentals`
  and `market_data.ingest_news` fetch through the existing vendors and save
  dated documents with `published_at` and `fetched_at`. Reads take an `as_of`
  and never return documents published after it.
- **Daily review numbers.** `realized_pnl` comes from the latest broker realized
  results for the day (Phase I), and `costs` from the day's research token use.
- **External scheduler.** `python -m trading_platform_api.worker_service --tick`
  queues the due jobs once and exits, so cron or Windows Task Scheduler can drive
  the schedule while the worker runs separately. Each job still runs at most once
  a day. US exchange holidays are skipped.
- **Secrets in the OS keychain.** The Robinhood refresh token can be kept in the
  OS keychain (`keyring`) instead of the credentials file, chosen with
  `TRADING_PLATFORM_SECRET_STORE=keyring`. The file keeps the non-secret fields.
- **CI and deployment.** A GitHub Actions workflow runs the API tests and the web
  type-check on every PR. Dockerfiles for the API/worker and the dashboard and a
  compose file run the API, worker and dashboard with one shared database volume.

**Done when:** a research parameter change takes effect only after approval,
fundamentals and news are stored and read point-in-time, the daily review shows
realized P&L and costs, `--tick` queues due jobs from an outside scheduler, the
refresh token can live in the keychain, and CI runs on PRs.

### Phase K: Trusting the agents' reasoning (after J)

Phases C to J made the agents' orders safe: code sizes, gates and submits them.
The reasoning behind a rating is still taken on trust. This phase applies the
rule from section 2 to that reasoning, gives research changes a fixed test to
pass, and points an agent at the platform's own failures. Agents stay
read-only; nothing here places or changes an order.

**K.1 Evidence gate.** (Built: `research/evidence.py`.)

- Every tool result a research run receives, including the sentiment analyst's
  pre-fetched feeds, is stored as numbered evidence (`[E1]`, `[E2]`, ...) with the
  tool name, its arguments and the full text, and is shown to the model with its
  id. Resumable runs keep the evidence beside the checkpoint, so ids survive a
  resume.
- Analysts are told to cite the ids next to the figures they report. The
  Portfolio Manager sees an index of the evidence, and `PortfolioDecision` gains
  a list of claims, each with its text and the evidence ids behind it.
- Code checks the claims, not a model: every cited id exists in the run, and
  every number in a claim appears in the cited evidence, allowing for rounding,
  percent forms and K/M/B/T suffixes. Dates must appear as written. Whole numbers
  from 0 to 10 are exempt, since they are usually counts.
- A decision that makes no claims, has fewer than the minimum share of claims
  citing valid evidence (default 80%, the research parameter
  `evidence_min_cited_share`), or states a figure its evidence doesn't contain is
  held: the bridge treats it as `REVIEW` and creates no proposal. The rating is
  kept, so settlement still scores the decision. The audit log records the
  check, and `TRADING_PLATFORM_EVIDENCE_GATE=false` records without holding.
- The AI Desk shows each run's check and each claim with its evidence; the
  markdown report adds the check and the full evidence.

**K.2 Golden evals from settled decisions.** (Built: `research/golden.py`,
`research/golden_eval.py`.)

- A miner builds a fixed evaluation set from decisions whose outcome is known:
  settled research decisions (alpha against the benchmark) and broker-realized
  trades from Phase I. Each case holds the symbol, the date, the stored bars,
  news and fundamentals the agents could see (Phase J), and the outcome.
- Cases are selected, not sampled: clear wins, clear losses and the cases where
  the rating and the outcome disagreed most. An operator approves a case before
  it joins the set, so a noisy outcome doesn't become ground truth.
- `research.eval {set, parameters?}` replays the set with the active or a
  proposed parameter snapshot and records hit rate, mean alpha per rating, the
  evidence gate's pass rate, and tokens. Replays read only stored data, so the
  same set gives the same inputs every time.
- A research parameter change (Phase J) carries an eval result as its evidence.
  The approval shows the result next to the active snapshot's.
- An eval view compares two snapshots case by case.

**K.3 Triage agent for the platform's own failures.** (Built: `triage/`.)

- Triggered by a failed task, a live-safety error, a reconciliation mismatch, a
  broker rejection or an unknown agent order. It also runs on demand from the
  dashboard.
- Read-only tools: the audit log, task records and errors, proposals and broker
  orders, stored bars and documents, the safety report and the worker's logs.
- Output: a diagnosis whose claims cite evidence under the K.1 rules, a likely
  cause, and a suggested next step (for example re-ingest bars, re-sign in to
  Robinhood, cancel a stale order). It is stored with the incident and shown on
  the dashboard. The operator acts on it; the agent doesn't.
- Incidents with a confirmed cause become test cases for the triage agent the
  same way K.2 builds research cases.

**K.4 Later, once K.1 to K.3 exist.**

- **Ask the desk.** (Built: `desk.py`.) A read-only chat on the dashboard that answers questions
  such as "why did we buy NVDA on the 3rd?" from stored runs, proposals and the
  audit log, citing evidence the same way.
- **Dynamic specialists.** (Built: `research/planner.py`.) A primary agent chooses which analysts and tools each
  symbol gets (for example a deeper fundamentals pass in earnings week), within
  the approved analyst set and the token budget. Adopt it only if it beats the
  fixed graph on the K.2 set.
- **Entity graph.** Links between companies, sectors, suppliers, fund holdings
  and politicians, built from stored documents, as a tool for the analysts.

**Done when:** a research decision with an unsupported number is held at
`REVIEW`, a research parameter change can't be approved without an eval result
on the golden set, and a failed task or safety error gets a cited diagnosis on
the dashboard without anyone asking.

## 6. Dashboard additions

- Research runs: list with rating, cost and status. The detail view shows the
  analyst reports, both debates, the trader proposal and the PM decision.
- On each proposal, a link to its research run.
- Decision memory: settled decisions with alpha and reflection.
- A pipeline control: run a cycle now, with the watchlist and next scheduled run.

## 7. Suggested order and size

| Phase | Depends on | Rough size |
|---|---|---|
| Prereqs | none | small |
| A Data | Prereqs | medium |
| B LLM | Prereqs | small |
| C Graph | A, B | large |
| D Bridge | C | medium |
| E Orchestrator | D | medium |
| F Evaluation | C, E | medium |
| G Live readiness | E | large |
| I Robinhood MCP features | G | large |
| J Closing the gaps | I | medium |
| K Trusting the reasoning | J | large |

A and B can run in parallel. D is the most important new code, because it is
where an LLM's opinion becomes a bounded, reviewable order.
