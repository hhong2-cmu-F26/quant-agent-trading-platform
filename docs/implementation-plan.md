# Implementation Plan

This is the single plan for the platform. It replaces four earlier documents:

- the execution plan
- the prompt-derived design
- the step-by-step implementation plan
- the LLM research improvement plan

What is built and what is still open is tracked in [status.md](status.md), using the
phase and item numbers below.

## 1. What the platform is

An LLM-assisted trading platform for US equities with a deterministic trading
core. Robinhood Agentic Trading is the execution boundary. It has two halves:

- **The trading core decides and executes.**
  - durable order state machine
  - risk, protection, broker and policy reviews
  - broker boundary
  - reconciliation against broker-reported orders and fills
  - audit log, worker and dashboard
- **The research layer advises.** A multi-agent LLM graph (analysts, bull/bear
  debate, trader, risk debate, portfolio manager) produces a rating. It is
  evaluated and audited, and it never reaches the broker directly.

The requirements first came from a Chinese prompt document written for a crypto
futures system (`自动量化交易程序提示词文档.docx`). This repo trades equities, so
crypto-specific items (margin, funding fees, reduce-only orders) become broker
capability abstractions and risk checks that an asset class can specialise later.

## 2. Rules that don't change

**The LLM proposes, explains and rates. Deterministic code sizes, gates, submits
and reconciles.**

- An LLM decision becomes an order proposal, never a broker call.
- Quantity comes from a deterministic sizing function bounded by the risk limits.
  The trader's sizing text is advisory only.
- The trader's stop becomes a protection plan, which the protection review validates.
- A `REVIEW` rating, a missing rating, a failed model call or a failed evidence
  check produces no proposal, only an audit event.
- Auto-submit stays off for a live broker until the dry-run drill (Phase L) passes.

**Operating guardrails** (from the prompt document):

- Live strategy parameters change only through an approved change.
- Backtest conclusions stay separate from live execution rules.
- Uncertain rules are recorded as observations before they are promoted to live trading.
- Every live path keeps the safety invariants:
  - no duplicate strategy instances
  - no duplicate entries
  - no orphan positions
  - broker and local state consistent
  - every step traceable in the audit log
- Every change can be explained by:
  - the layer it affects
  - the files and functions it changes
  - its risk impact
  - how it was validated
  - how to roll it back

## 3. Architecture

Six layers from the prompt document, plus the research layer:

| Layer | Responsibility | Main modules |
|---|---|---|
| 1. Data | Bars, quotes, tradability, account, positions, orders, fills, fees; timestamp alignment, quality and staleness checks, point-in-time reads | `core/market_data.py`, `data/`, `core/store.py`, `core/sqlite_store.py` |
| 2. Signal | Features, candidate signals, quality, priority, duplicate suppression, validity windows | `strategies/momentum.py`, `research/` (ratings) |
| 3. Position | Sizing from equity and buying power, portfolio limits, same-symbol duplicate controls | `trading/risk.py`, `research/bridge/plan.py` |
| 4. Execution | Broker review, placement, cancellation, status confirmation, local write-back | `trading/orders.py`, `broker/gateway.py`, `trading/execution_policy.py` |
| 5. Risk | Stops and protection, duplicate-instance and orphan-position checks, reconciliation, staleness and expiry filters | `trading/protection.py`, `trading/protective_orders.py`, `trading/reconciliation.py`, `trading/live_safety.py` |
| 6. Monitoring and review | Audit log, daily review, closed-trade follow-up, grouped performance, safety checks, observations | `ops/daily_review.py`, `strategies/scoring.py`, `ops/observations.py`, `assistants/triage/` |
| Research (advisory) | LLM graph, decision memory, evidence gate, evals, desk | `research/`, `assistants/desk.py` |

Mapping from the prompt document to modules:

| Prompt | Where it lives |
|---|---|
| Program control | These rules, the change discipline, rollback notes |
| Functional description | Data, signal, position, execution, risk, logging, replay, observation registry |
| Architecture | The six layers |
| Backtest | Backtest engine, scoring, out-of-sample metadata, grouped statistics |
| Live check | Portfolio sync, order sync, orphan-position, protection and duplicate-worker checks |
| Daily review | Account P&L, costs, trade statistics, grouped performance, post-exit tracking, safety anomalies |

**Agent roles:**

- User copilot
- Market research
- Data quality
- Quant research
- Backtest
- Risk
- Execution
- Monitoring
- The research graph's roles: analysts, researchers, trader, risk debaters, portfolio manager
- Triage
- Options strategist (Phase O)

## 4. Phases

Each phase ends with tests and a dashboard surface. "Done when" is the acceptance check.

### Phase 0: Trading core

The deterministic platform the rest builds on.

1. **Agent OS:**
   - agent registration, roles and heartbeat
   - durable tasks and messages
   - a worker loop that can run continuously or for a fixed number of iterations
2. **Safe order flow:**
   - proposal → risk review → protection review → broker review → policy approval → submit → reconcile
   - cancellation
   - a full audit trail
   - mock broker first
3. **Quant core:**
   - bar storage
   - quality checks (duplicates, invalid OHLC, gaps, stale bars)
   - features
   - a long-only momentum strategy
   - paper replay
   - backtests with grouped performance (timeframe, trigger, risk level, regime)
   - risk-adjusted scorecards with out-of-sample metadata
4. **Robinhood boundary:**
   - account, portfolio, quotes, tradability, order review, place, cancel and order sync behind `BrokerGateway`
   - the mock gateway stays the default
5. **Dashboard:**
   - account and risk
   - agents and tasks
   - proposals
   - broker orders
   - backtests and scores
   - audit log
   - worker and sync controls
6. **Workers:**
   - portfolio sync, order reconciliation, market checks, backtests
   - live safety check and daily review as durable tasks
7. **Observation registry:** candidate rules recorded and reviewed before they can trade.
8. **Live safety check:**
   - pending and running tasks
   - duplicate strategy tasks
   - stale data
   - account availability
   - broker/local position mismatch
   - old submitted orders
   - missing reconciliation
9. **Protection abstraction:** protection per broker and asset class. Equities start with policy annotations and sell-side exit checks.
10. **Daily review report:**
    - account summary, P&L and trade counts
    - costs and drawdown
    - current risk and anomalies
    - the next observation focus
11. **Parameter governance:** snapshots and change proposals. A change becomes active only after approval.
12. **Production transport:** Robinhood MCP behind `RobinhoodMCPGateway`.

**Done when:** a proposal goes through every gate to a reconciled mock fill, with
every step in the audit log.

### Prerequisites for the research layer

- Python 3.11 or newer.
- Research dependencies: `langgraph`, its SQLite checkpointer, LangChain core and providers, `pandas`, `yfinance`, `stockstats`.
- An `integration` pytest marker, so tests that call real models or vendors are skipped by default.
- A fixed pytest temp directory.

### Phase A: Data layer

- Point-in-time rules: every read takes an `as_of` and never returns rows dated after it.
- Symbol normalisation, typed vendor errors, a vendor router and the Yahoo OHLCV vendor.
- `market_data.ingest_bars`: fetch, normalise, store, run the quality check and audit any issues.

**Done when:** the momentum strategy runs from ingested bars and the look-ahead tests pass.

### Phase B: LLM layer

- Provider settings and a chat-model factory. The default is Anthropic: a deep model and a quick model.
- Typed decision schemas, structured output, and a rating parser with a `REVIEW` fallback.
- A scripted model, so the graph tests run offline and deterministically.

**Done when:** a structured call returns a typed decision from the scripted model,
and malformed output becomes `REVIEW`.

### Phase C: Research graph

- Analysts, bull/bear researchers, trader, risk debaters and portfolio manager, with a cap on tool rounds.
- Tools read the store first. They fetch live only as a fallback, and that fallback also writes to the store.
- Portfolio context comes from broker-synced account state and positions.
- `research.analyze` saves a research run: reports, debates, decision, rating and usage. It creates no order.

**Done when:** an end-to-end graph test passes on the scripted model.

### Phase D: Decision → proposal bridge

| Rating | Holding now? | Result |
|---|---|---|
| Buy | any | BUY, full target size |
| Overweight | any | BUY, half target size |
| Hold | any | no proposal |
| Underweight | yes | SELL, half the position |
| Sell | yes | SELL, the whole position |
| Underweight / Sell | no | no proposal (long-only) |
| REVIEW | any | no proposal; operator message |

- Size = min(target notional for the rating, risk limit, buying power), divided by a limit price from the latest quote plus a buffer.
- The trader's entry price is used only if it is within a set distance of the quote.
- The trader's stop becomes the protection plan. A buy with no usable stop gets the default maximum loss.
- The rationale links to the research run.

**Done when:** a table test covers every row, and the bridge's proposals pass the
existing reviews unchanged.

### Phase E: Orchestrator and scheduler

- `pipeline.run_cycle`, in order:
  1. portfolio sync
  2. ingest
  3. live safety check (abort on errors)
  4. research for each symbol
  5. bridge
  6. risk, protection, broker and policy reviews
  7. stop at approved-for-execution unless auto-submit is on
  8. reconcile
- `research.settle_decisions` scores decisions against a benchmark once their holding window has traded, and writes a reflection.
- Lessons known by the trade date are fed into later runs.
- The scheduler queues the pre-open cycle, plus settlement and the daily review after the close, on exchange trading days.

**Done when:** one worker run takes a watchlist from no data to reviewed proposals
against the mock broker.

### Phase F: Evaluation

- `research.backtest` runs the graph over a date grid using point-in-time data only, settles each decision, and stores a backtest record.
- Scorecards report hit rate and mean alpha for each rating, next to the momentum strategy.
- Research settings (models, analysts, debate depth, sizing) come under parameter governance.

**Done when:** the dashboard shows the LLM and momentum scorecards side by side.

### Phase G: Live readiness

- MCP Streamable HTTP:
  - the `initialize` handshake
  - session ids
  - SSE responses
  - OAuth refresh
  - tool names checked against the real server
- A paper broker that fills limit orders against stored bars.
- An API token on state-changing requests. Secrets live in the environment or the OS keychain, never in the database.
- LLM limits: a daily token budget, a per-run time limit, and every prompt and response hashed into the run's usage ledger.

**Done when:** a paper cycle produces positions, and a live broker can't be
reached without a token.

### Phase H: Data and provider breadth

- **More vendors:** SEC EDGAR, FRED, Polymarket and Alpha Vantage.
- **Sentiment analyst:** news, StockTwits and Reddit.
- **Runs and benchmarks:** checkpoint resume for interrupted runs, and per-exchange benchmarks.
- **Model providers:** Google, Azure, Bedrock and the OpenAI-compatible providers.
- **Outputs:** markdown reports and a research CLI.

### Phase I: Robinhood features

1. **Safety for orders already placed:**
   - exits held at Robinhood (take-profit and stop, one cancels the other), checked against the broker's OCO rules first
   - stale approvals declined
   - agent orders that no proposal accounts for block live safety
2. **Real results:** realized P&L and trade history, attributed to strategies through their proposals and shown on the scorecard.
3. **Research data:**
   - Robinhood bars and index values
   - earnings, financials, analyst ratings, fundamentals, indicators and politician trades
   - every one filtered point-in-time

**Done when:** a filled buy gets a broker-side exit, stale approvals are declined,
unknown orders block live safety, and the scorecard shows realized results.

### Phase J: Closing the gaps

- **Research settings under approval:** an allowed parameter set, strict validation, and the active snapshot recorded on each run.
- **Stored news and fundamentals:** ingested and read point-in-time.
- **Daily review numbers:** realized gain and LLM cost.
- **Outside scheduler:** `worker_service --tick`, with NYSE holidays skipped.
- **Refresh token:** can be kept in the OS keychain.
- **Build and deploy:**
  - CI on every PR
  - Dockerfiles and a compose file

### Phase K: Trusting the agents' reasoning

Agents stay read-only. Nothing in this phase places or changes an order.

- **K.1 Evidence gate.**
  - Every tool result is kept as numbered evidence, and the Portfolio Manager's claims cite it.
  - Code checks that every cited id exists and every figure appears in the cited evidence.
  - A decision that fails the check is held at `REVIEW`.
- **K.2 Golden evals.**
  - Cases are mined from settled decisions and realized trades, with the stored data the agents saw copied in.
  - An operator approves each case.
  - `research.eval` replays the set from that data only.
  - A research parameter change needs an eval result to be approved.
- **K.3 Triage agent.**
  - Failed tasks, safety errors, reconciliation mismatches, broker rejections and unknown orders open incidents.
  - A read-only agent diagnoses each one with cited evidence.
  - The operator confirms the cause, and confirmed incidents become replayable cases.
- **K.4 Later items:**
  - **Ask the desk:** a read-only chat about what the platform did.
  - **Dynamic specialists:** a planner narrows the analysts per symbol and day. Its approval needs an eval that beats the fixed graph.
  - **Entity graph:** links between companies, sectors, suppliers, fund holdings and politicians, built in code from stored documents (news, fundamentals, holders, politician trades) read point-in-time. Given to the fundamentals analyst as a tool.

**Done when:**

- an unsupported number holds a decision at `REVIEW`
- a research change can't be approved without a golden-set eval
- a failure gets a cited diagnosis without anyone asking for one

### Phase L: Live rollout

Operator steps, run against the paper broker and then the real broker, with code that judges each step from the platform's records.

- **Dry-run drill** ([dry-run-drill.md](dry-run-drill.md)):
  1. ten trading days of paper cycles that meet the runbook's pass criteria, judged by the drill report (`trading_platform_api.ops.drill`, `GET /live/drill`)
  2. then a week of small manual live orders
  3. only after that, consider auto-submit
- **Verify real replies:** the live gateway records the replies to order placement, exits, cancels, approvals and trade history. `trading_platform_api.broker.mcp.reply_check` lists every field the parser relies on that a real reply lacks.
- **Watch the evidence gate and the desk on a live model:** `GET /live/model-checks` gives the gate's pass rate and cited share, and how often the desk and triage stop at the tool-round cap.

**Done when:** the drill report shows ten passing days, `reply_check` reports every tool verified, and the live-model figures have been read and accepted.

### Phase M: Agent credit

Agents earn credit for calls that prove right and trades that make money, and lose
it for wrong calls and losing trades. The credit decides how much the platform
listens to them. The full design is in [agent-credit.md](agent-credit.md).

- **What's scored, and by whom:**
  - Each settled decision is scored by code from stored prices, never by a model.
  - The direction score is the settled alpha divided by the symbol's volatility over the window.
  - A closed trade adds its realized result per unit of initial risk.
  - Hold earns little and loses on big moves, so always holding doesn't pay.
  - `REVIEW` isn't punished, but its rate is tracked.
- **Who earns it:** a credit key per role, agent and model.
  - Scored: the Portfolio Manager, Trader, Research Manager and each analyst (from a new structured lean).
  - Not scored: the bull and bear researchers, who are assigned a side.
  - Backtests keep a separate ledger. Eval replays earn nothing.
- **The record:**
  - An append-only ledger of points, and a balance.
  - The platform acts on a reliability score: the weighted mean score, shrunk toward zero, decaying with a 60-day half-life, with an 80% interval.
- **What it changes:**
  - The agents' prompts: each scored role sees its record, and the Portfolio Manager sees each analyst's.
  - Costly mistakes become pinned lessons and golden-eval candidates.
  - Sizing, by tier: Trusted, Standard, Watch ×0.5 with a person's approval, and Probation, shadow-only until the record recovers.
  - Credit can cut risk by itself. Adding risk needs an approved change. No gate or risk limit is ever skipped.
- **Steps:**
  - **M.1** Ledger and score, observe only.
  - **M.2** Analyst leans.
  - **M.3** Records in prompts, approved with a golden-set eval.
  - **M.4** Sizing and probation, turned on only after Phase L passes and 40 trading days of M.1.
  - **M.5** Later: the risk debaters and the planner.

**Done when:**

- every settled decision and closed trade has exactly one ledger entry
- a run's prompt shows the records as they stood on its trade date
- a key on probation keeps being scored but makes no proposals, and leaves probation only with an approval

### Phase N: Alpha model for China A-shares

The platform will trade China A-shares beside US equities. Phase N adds a learned,
cross-sectional alpha model for A-shares, built with qlib, which was made for that
market. The US alpha model is left open. The full design is in
[qlib-alpha-model.md](qlib-alpha-model.md).

- **Markets:** symbols, bars, orders, positions and parameters get a market. US
  rows default to `US` and the US path doesn't change. China gets its own
  calendar, CNY, the CSI300 benchmark, A-share rules (100-share lots, T+1, price
  limits, stamp duty) and its own broker.
- **Where it runs:** its own Python 3.12 package (`packages/alpha-model`). The
  platform never imports qlib. It reads bars and posts score sets through the API.
- **The model:** qlib's standard CSI300 workflow: Alpha158 features, LightGBM,
  retrained monthly. The spike must reproduce qlib's published results first.
- **What it changes:** a deterministic strategy, `qlib_alpha_cn_v1`, turns the
  scores into proposals that pass the A-share checks and every gate. Shadow first,
  then paper, then live, each step an approved change.
- **Broker:** Robinhood doesn't trade A-shares. The paper broker gets the A-share
  rules; a live CN broker is an open decision.
- **Steps:**
  - **N.0** Spike: reproduce qlib's CSI300 benchmark, then decide.
  - **N.1** Markets and CN data.
  - **N.2** The alpha-model package.
  - **N.3** Score sets in the platform.
  - **N.4** Shadow observations, score cards and the CN paper broker.
  - **N.5** Proposals on the paper broker; live waits for the broker decision.
  - **N.6** Later: more models, CSI500, CN symbols in the LLM research.

**Done when:**

- a score set that could have seen the trade date's bars is refused
- every `qlib_alpha_cn_v1` proposal is in 100-share lots and passes the price-limit, T+1 and other gates
- the US cycle runs exactly as before, with or without the CN market configured

### Phase O: Options trading

US equity options, from the broker gateway to the LLM agents. The full design is
in [options-trading.md](options-trading.md).

- **Rules:** the LLM picks intent (structure, horizon, target delta); code picks the
  contract, sizes it and computes its max loss. Nothing with undefined risk, and no
  position is held into expiration. Shares and options count as one book.
- **Allowed:** long calls and puts, covered calls, cash-secured puts; vertical
  spreads later. Never naked short options or 0DTE.
- **Broker:** option methods on `BrokerGateway`, the mock and paper brokers. The
  Robinhood adapter gets them only if Robinhood's agent server offers option tools;
  otherwise options stay on paper.
- **Risk and exits:** payoff in code, `OptionRiskLimits`, share locks for covered
  calls, cash reservations for puts, an in-hours `options.manage_positions` job, and
  reconciliation of exercises, assignments and expirations.
- **LLM:** an Options Strategist after the Portfolio Manager outputs an
  `OptionsIntent`; read-only chain, IV and expected-move tools; the evidence gate,
  a golden-set eval and its own credit key.
- **Switch:** `TRADING_PLATFORM_OPTIONS_MODE` off, shadow, paper, live; option orders
  always need a person's approval.
- **Steps:**
  - **O.0** Broker capabilities: what Robinhood's agent server offers for options.
  - **O.1** Contracts, data and pricing.
  - **O.2** Gateway and paper broker.
  - **O.3** Risk, exits and lifecycle.
  - **O.4** Rule-based covered calls and cash-secured puts, shadow then paper.
  - **O.5** LLM support and long calls and puts.
  - **O.6** Vertical spreads.

**Done when:**

- every option proposal has a max loss computed in code and passes every gate
- no option position reaches its last trading day open
- with options off, every equity test and cycle behaves exactly as before

### Phase P: Validation and safety hardening

Platform-wide improvements found by reviewing HKUDS/Vibe-Trading. The full design is
in [validation-and-safety.md](validation-and-safety.md). Items specific to Phases N
and O are folded into their designs.

- **Safety:** a kill switch on the broker gateway that blocks every order call but
  never a stop; a mandate with trades per day, total exposure, allowed instruments
  and an expiring consent; a worker heartbeat with reconciliation before restart.
- **Validation:** a permutation test, a bootstrap Sharpe interval and walk-forward
  windows on every backtest; a strategy that fails them is `unproven` and can't be promoted.
- **Agents:** eval cases for known data mistakes (lookahead, splits, units, FX,
  window edges, train-only selection, filing dates); the evidence gate extended to
  every number in the summary and thesis.
- **Operations:** notifications for approvals, halts and the daily review; risk
  contributions, drawdown episodes and a correlation regime flag in the daily review;
  per-field data availability; declared broker capabilities.
- **Steps:** P.1 kill switch, P.2 mandate, P.3 backtest validation, P.4 data-mistake
  evals, P.5 grounding every number, P.6 worker liveness, P.7 notifications, P.8 risk
  context, P.9 data availability, P.10 broker capabilities.

**Done when:**

- with the halt set, no order reaches any broker, and every stop stays
- every score card shows its validation, and an unproven strategy can't be promoted
- an expired consent stops live submissions without a code change

### Phase Q: Backtest realism and ranked momentum (US)

Found by reviewing zipline, vnpy and quant-trading against the US strategy layer. The
full design is in [backtest-realism.md](backtest-realism.md).

- **Realism:** orders fill on the bar after the signal; basis-point and volume-share
  costs, with results after costs on every score card; features on split-adjusted bars;
  NYSE early closes in the calendar and in decision settlement.
- **Strategy:** `ranked_momentum_us_v1` ranks the most liquid US stocks by 12-1 momentum
  and holds the top decile, long only, rebalanced monthly. It runs beside
  `long_momentum_v1` and is compared with it and SPY.
- **Controls:** a restricted list and a leverage cap of 1.0 in the risk gate.
- **Steps:** Q.1 next-bar fills, Q.2 costs, Q.3 adjusted prices, Q.4 early closes,
  Q.5 ranked momentum, Q.6 controls.

**Done when:**

- no backtest fills at the price of the bar that made its signal
- every score card shows results after costs
- `ranked_momentum_us_v1` has enough trades for Phase P.3's tests and a score card
  against SPY and `long_momentum_v1`

### Phase R: Strategy registry and capital split

How quant and agentic strategies, in US and CN markets, run side by side. The full
design is in [strategy-registry.md](strategy-registry.md).

- **Registry:** each strategy is an entry with its market, mode (`off`, `shadow`,
  `paper`, `live`), schedule, universe and budget. Raising a mode is an approved change
  that meets its phase's promotion bar. Phase N's and Phase O's modes become registry
  entries.
- **Shared path:** strategies differ only in how they produce order intents. The order
  workflow and its gates, the broker gateway and Robinhood MCP client, live safety,
  reconciliation, the kill switch and mandate, scoring, credit and the scheduler are
  shared by every strategy and market.
- **Sleeves and budgets:** every position belongs to one strategy's sleeve (or the
  `manual` sleeve); a strategy sells only its own shares and spends only its budget,
  under the account limits and the mandate.
- **Netting:** intents are collected per cycle and processed by priority, exits first;
  crossed orders on one symbol are flagged, not netted.
- **Combined strategies:** a quant strategy's candidates reviewed by the research graph,
  which may only veto. `ranked_momentum_llm_review_v1` is scored next to its source.
- **Steps:** R.1 registry, R.2 sleeves, R.3 budgets, R.4 netting, R.5 combined
  strategies, R.6 scheduler and dashboard from the registry.

**Done when:**

- turning a strategy on, off or up a mode is an audited registry change
- every share belongs to exactly one sleeve, and no strategy sells another's shares
- a strategy can't spend beyond its budget
- `ranked_momentum_llm_review_v1` has a score card next to `ranked_momentum_us_v1`

## 5. Order

| Phase | Depends on |
|---|---|
| 0 Trading core | none |
| Prerequisites | 0 |
| A Data, B LLM | Prerequisites (A and B can run in parallel) |
| C Graph | A, B |
| D Bridge | C |
| E Orchestrator | D |
| F Evaluation | C, E |
| G Live readiness | E |
| H Data and providers | C |
| I Robinhood features | G |
| J Closing the gaps | I |
| K Trusting the reasoning | J |
| L Live rollout | G, I, K.1 |
| M Agent credit | F, I, K.2; M.1–M.3 can run during L, M.4 needs L |
| N Alpha model (China) | 0, A, F; independent of L; N.5 live needs a CN broker |
| O Options | D, G, K.1; O.0–O.4 can run during L; live needs L and the broker's option tools; O.5 needs M |
| P Validation and safety | none; P.1 before L goes live; P.3 before any promotion in N or O |
| Q Backtest realism (US) | 0, F; Q.1 before P.3's results count; Q.5 needs P.2 for its limits |
| R Strategy registry | G, M; R.1–R.2 before a second strategy goes to paper (Q.5, N.4, O.4); R.3–R.4 before two are live; R.5 needs Q.5 |

Phase D is the most important code: it is where a model's opinion becomes a bounded,
reviewable order.

## 6. Left out on purpose

- Crypto, extended-hours and dollar-amount orders: each needs its own risk rules.
  (Options moved to Phase O.)
- Robinhood banking and credit-card tools: no trading use.
- Posting research to social media.
- Localisation of prompts.
