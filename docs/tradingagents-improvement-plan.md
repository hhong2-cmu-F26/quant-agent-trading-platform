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
| `graph/checkpointer.py` | `research/checkpoint.py` | SQLite checkpoints in `apps/api/data/checkpoints/`, so a crashed run can resume. |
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
2. New dependencies in `apps/api/requirements.txt`: `langgraph`,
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

A and B can run in parallel. D is the most important new code, because it is
where an LLM's opinion becomes a bounded, reviewable order.
