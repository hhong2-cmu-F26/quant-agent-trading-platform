# Status: what's done and what's not

Tracks [implementation-plan.md](implementation-plan.md), phase by phase. As of
`main` at `e5dfdec` (2026-12-07), after PR #36, which put each part of
`trading_platform_api` in its own folder. PRs #22, #24, #31 and #32 were closed
unmerged; the M.1 and M.2 work landed through #34.

CI runs on every PR: format, lint, pylint, the offline API tests (also on
Python 3.11), the dashboard type-check and build, and the compose check.
Locally on Python 3.13, 799 tests pass and 2 are skipped (the keychain test
without `keyring`, and a POSIX-permissions test on Windows).

## Summary

| Phase | State | PR |
|---|---|---|
| 0 Trading core | Done | before #1 |
| Prerequisites | Done | #1 |
| A Data layer | Done | #2 |
| B LLM layer | Done | #3 |
| C Research graph | Done | #4 |
| D Decision → proposal bridge | Done | #5 |
| E Orchestrator and scheduler | Done | #6 |
| F Evaluation | Done | #7 |
| G Live readiness | Done in code; not verified against the real broker | #8, #10 |
| H Data and provider breadth | Done | #9 |
| I Robinhood features | Done in code; parsing not verified on real replies | #11, #12 |
| J Closing the gaps | Done; Docker stack and OS keychain verified | #13, #14, #28 |
| K.1 Evidence gate | Done; not run on a live model | #15 |
| K.2 Golden evals | Done; golden set empty | #18 |
| K.3 Triage agent | Done; scripted model only | #19 |
| K.4 Ask the desk | Done; scripted model only | #20 |
| K.4 Dynamic specialists | Done; off until an eval beats the fixed graph | #21 (via #23) |
| K.4 Entity graph | Done; not run on a live model | #26 |
| L Live rollout | Tooling done; the drill and live checks not run | #27, #29 |
| Review of PRs #1–#21 | Done | #25 |
| M Agent credit | M.1 to M.4 built; observe by default, prompt and size not turned on | #30, #34, #35 |
| Module layout | Done; one folder per module | #36 |

## Done

### Phase 0: Trading core (before #1)

- [x] 1 Agent OS: registry, roles, heartbeat, durable tasks and messages, worker loop
- [x] 2 Safe order flow: proposal state machine, risk/protection/broker/policy reviews, cancellation, reconciliation, audit log
- [x] 3 Quant core: bar storage, quality checks, features, momentum strategy, paper replay, backtests, grouped performance, scorecards
- [x] 4 Robinhood boundary behind `BrokerGateway`, mock by default
- [x] 5 Dashboard
- [x] 6 Workers for sync, reconciliation, market checks, backtests, live safety and daily review
- [x] 7 Observation registry
- [x] 8 Live safety check
- [x] 9 Protection abstraction
- [x] 10 Daily review report
- [x] 11 Parameter governance
- [x] 12 Production transport (`RobinhoodMCPGateway`)

### Prerequisites (#1)

- [x] Python 3.11+, research dependencies, `integration` test marker, fixed pytest temp dir

### Phase A: Data layer (#2)

- [x] Point-in-time reads with `as_of`
- [x] Symbol normalisation, typed vendor errors, vendor router, Yahoo bars
- [x] `market_data.ingest_bars` with quality checks and audit

### Phase B: LLM layer (#3)

- [x] Provider settings and chat-model factory (deep and quick models)
- [x] Typed decision schemas, structured output, rating parser with `REVIEW` fallback
- [x] Scripted model for offline tests

### Phase C: Research graph (#4)

- [x] Analysts, bull/bear debate, trader, risk debate, portfolio manager, tool-round cap
- [x] Tools read the store first; live fallback writes to the store
- [x] Portfolio context from broker-synced state
- [x] `research.analyze` saves each run, creates no order

### Phase D: Decision → proposal bridge (#5)

- [x] Rating → BUY/SELL table, long-only
- [x] Deterministic sizing bounded by risk limits and buying power
- [x] Trader's stop becomes a protection plan; default maximum loss otherwise
- [x] `research.propose`, rationale linked to the run

### Phase E: Orchestrator and scheduler (#6)

- [x] `pipeline.run_cycle` through all reviews, auto-submit gated
- [x] Decision settlement with reflections fed into later runs
- [x] Scheduler: pre-open cycle, post-close settlement and daily review
- [x] AI Desk tab

### Phase F: Evaluation (#7)

- [x] `research.backtest` over a date grid
- [x] Per-rating hit rate and alpha, side by side with momentum
- [x] Research settings under parameter governance (completed in J)

### Phase G: Live readiness (#8, #10)

- [x] MCP Streamable HTTP: handshake, sessions, SSE, OAuth refresh
- [x] Tool names matched to the live server; `mcp_login` (OAuth with PKCE) and `mcp_check` (#10)
- [x] Paper broker filling against stored bars
- [x] API token on state-changing requests; auto-submit off for a live broker
- [x] Daily token budget, per-run time limit, hashed prompts in the usage ledger
- [x] Dry-run drill runbook written

### Phase H: Data and provider breadth (#9)

- [x] SEC EDGAR, FRED, Polymarket, Alpha Vantage
- [x] Sentiment analyst (news, StockTwits, Reddit)
- [x] Checkpoint resume, per-exchange benchmarks
- [x] Google, Azure, Bedrock and OpenAI-compatible providers
- [x] Markdown reports and research CLI

### Phase I: Robinhood features (#11, review fixes #12)

- [x] Exit orders held at Robinhood (take-profit + stop, OCO), rechecked after partial fills
- [x] Stale approvals declined
- [x] Unknown agent orders block live safety
- [x] Realized P&L by strategy on the scorecard
- [x] Robinhood bars, index values and research tools, filtered point-in-time
- [x] Broker tab

### Phase J: Closing the gaps (#13, #14)

- [x] Research settings under approval, active snapshot recorded on each run
- [x] Stored news and fundamentals read point-in-time
- [x] Daily review with realized gain and LLM cost
- [x] `worker_service --tick`, NYSE holidays skipped
- [x] Refresh token in the OS keychain (optional)
- [x] CI on every PR (#13), Dockerfiles, compose and the compose check

### Phase K: Trusting the agents' reasoning

- [x] K.1 Evidence gate (#15): numbered evidence, cited claims, figures checked, failing decisions held at `REVIEW`
- [x] K.2 Golden evals (#18): mined cases with copied data, operator approval, `research.eval`, eval required for research changes, Evals tab
- [x] K.3 Triage agent (#19): incidents from failures, cited diagnosis, operator confirmation, replayable cases, Triage tab
- [x] K.4 Ask the desk (#20): read-only chat with checked citations, Ask tab
- [x] K.4 Dynamic specialists (#21): planner narrows analysts and tool rounds; approval needs an eval that beats the fixed graph
- [x] K.4 Entity graph (#26): built in code from stored documents, point-in-time. It links followed companies through sector and industry, shared top holders, politicians' disclosed trades and news naming another followed company. Holders and politician trades are ingested by a new post-close `market_data.ingest_relations` job. The fundamentals analyst gets `get_entity_links`, and `GET /research/entity-graph` returns the graph

### Review of PRs #1–#21 (#25)

- [x] Paper book locked across processes; no fills on a bar known when the order was placed; no sells past the shares held
- [x] Blocked exits retried; shares left after a partial sell protected again
- [x] Backtest lessons kept inside their backtest; backtest runs never proposed
- [x] Token budget counted by New York market date
- [x] Scheduler errors and bad closed dates no longer stop the worker; pre-open cycle skipped after the close
- [x] Dynamic selection must match the fixed graph's directional calls on fully scored evals
- [x] Runs sharing a checkpoint thread take turns
- [x] MCP credentials written owner-only
- [x] Letters-only bases on Tokyo's `.T` are US share classes, scored against SPY
- [x] Evidence records positional tool arguments by name
- [x] The eval's per-rating figure is renamed `mean_outcome_return` (alpha when settled, realized return for closed trades)
- [x] CI also runs the API tests on Python 3.11
- [x] Desk and triage tools say when a search stopped at its scan cap
- [x] Desk and triage tool results are fenced as data; their prompts say not to follow text inside them
- [x] Live Safety table rows have unique React keys

## Not done

### Planned work

Every phase up to K is built, and so are M.1 to M.4 of Phase M, agent credit
([agent-credit.md](agent-credit.md), designed in #30, M.1 to M.3 merged in #34,
M.4 in #35). Credit runs in `observe` mode. Turning on `prompt` needs a
golden-set eval, and `size` waits for Phase L and 40 trading days of credit
history. What is left is running Phase L and M.5.

- [x] **M.1 Ledger and score, observe only:**
  - credit entries for settled decisions and closed positions, posted by the post-close settle task
  - the reliability score, its interval, and the tier each key would have
  - `GET /agents/credit`, `GET /agents/credit/ledger`, the Credit tab and a line in the daily review
- [x] **M.2 Analyst leans:** each analyst opens its report with a lean (direction and confidence; the sentiment analyst's comes from its band header). It's read in code, stored on the run (`analyst_leans`) and scored like a rating: high confidence counts as Buy or Sell, the rest as Overweight or Underweight.
- [x] **M.3 Records in prompts** (`credit_mode` prompt or size):
  - each scored role sees its record as of the trade date, in a fenced data block stored on the run (`credit_records`)
  - the Portfolio Manager also sees the analysts' records
  - costly mistakes are pinned with their reflections and become `costly_loss` golden candidates
  - turning records on needs a golden-set eval no worse than one without them; the approval keeps both eval ids
- [x] **M.4 Sizing and probation** (`credit_mode` size; built, not turned on):
  - the tier in force per Portfolio Manager key multiplies the bridge's notional, and the proposal carries `credit_tier`
  - Watch proposals need a person's approval; probation is shadow-only for buys (no proposal, `credit_shadow_run`), and sells still go through
  - lowering a tier is automatic; a raise waits for `POST /agents/credit/tiers/approve`
  - turning sizing on needs 40 trading days of credit history (and Phase L, the approver's call)
- [ ] **M.5 Later:** the risk debaters scored against a sizing counterfactual; the planner reads analysts' sector records.

Phase N, the qlib alpha model for China A-shares
([qlib-alpha-model.md](qlib-alpha-model.md)), is designed and not started. The US
alpha model is left open.

- [ ] **N.0 Spike:** reproduce qlib's CSI300 Alpha158 + LightGBM benchmark outside the platform
- [ ] **N.1 Markets and CN data:** market field, CN calendar, CNY, CSI300 benchmark, CN data vendor, dated CSI300 membership, `GET /alpha/bars`
- [ ] **N.2 Alpha-model package:** Python 3.12 package and Dockerfile, export to qlib's format, model versions
- [ ] **N.3 Score sets:** `AlphaScoreSet`, `POST /alpha/scores` with its lookahead checks, CN scheduler jobs
- [ ] **N.4 Shadow and CN paper broker:** `qlib_alpha_cn_v1` observations, settlement, score cards; A-share rules in the paper broker
- [ ] **N.5 Proposals:** through every gate on the paper broker; live waits for a CN broker decision
- [ ] **N.6 Later:** more models, CSI500, CN symbols in the LLM research

Phase O, options trading ([options-trading.md](options-trading.md)), is designed
and not started.

- [ ] **O.0 Broker capabilities:** run the MCP tool check; record Robinhood's option tools, levels and reply shapes, or decide paper-only
- [ ] **O.1 Contracts, data and pricing:** option types, OCC symbols, chain snapshots, Black-Scholes pricing and Greeks, IV rank, earnings dates
- [ ] **O.2 Gateway and paper broker:** option methods, mock and paper implementations with expiration and assignment
- [ ] **O.3 Risk, exits and lifecycle:** payoff, `OptionRiskLimits`, share locks and cash reservations, `options.manage_positions`, option events in reconciliation
- [ ] **O.4 Rule-based:** covered calls and cash-secured puts, shadow then paper
- [ ] **O.5 LLM support:** tools, Options Strategist, `OptionsIntent`, evidence gate, golden-set eval, credit; long calls and puts
- [ ] **O.6 Spreads:** multi-leg orders, vertical spreads

Phase P, validation and safety hardening
([validation-and-safety.md](validation-and-safety.md)), is designed and not started.
P.1 is needed before Phase L goes live, and P.3 before any promotion in N or O.

- [ ] **P.1 Kill switch:** `HaltGuard` on the gateway, `HALT` sentinel files, `POST /live/halt` and `/live/resume`, automatic halt on reconciliation mismatches
- [ ] **P.2 Mandate:** trades per day, total exposure, allowed instruments, universe filters, expiring consent
- [ ] **P.3 Backtest validation:** permutation test, bootstrap Sharpe interval, walk-forward; `unproven` on score cards
- [ ] **P.4 Data-mistake evals:** lookahead, splits, share units, FX, window edges, train-only selection, missing prices, filing dates
- [ ] **P.5 Grounding every number:** the evidence gate covers the summary and thesis
- [ ] **P.6 Worker liveness:** worker heartbeat; reconcile before a restarted worker runs a cycle
- [ ] **P.7 Notifications:** approvals, safety failures, halts and the daily review to a channel
- [ ] **P.8 Risk context:** risk contributions, drawdown episodes, correlation regime in the daily review
- [ ] **P.9 Data availability:** per-field `verified` / `assumed` / `unknown`
- [ ] **P.10 Broker capabilities:** declared per gateway and instrument, checked before review

Phase Q, backtest realism and ranked momentum for the US
([backtest-realism.md](backtest-realism.md)), is designed and not started. Q.1 is
needed before P.3's results count.

- [ ] **Q.1 Next-bar fills:** a signal fills on the next bar, in backtests and the paper broker
- [ ] **Q.2 Costs:** basis-point and volume-share models; results after costs on score cards
- [ ] **Q.3 Adjusted prices:** split-adjusted features, as-traded fills
- [ ] **Q.4 Early closes:** NYSE 1 p.m. closes in the calendar and in decision settlement
- [ ] **Q.5 Ranked momentum:** `ranked_momentum_us_v1` over a liquid universe, monthly, shadow then paper
- [ ] **Q.6 Controls:** restricted list and leverage cap in the risk gate

Phase R, the strategy registry and capital split
([strategy-registry.md](strategy-registry.md)), is designed and not started. R.1 and
R.2 are needed before a second strategy goes to paper.

- [ ] **R.1 Registry:** markets, strategies, modes, approved raises, seeded from today's settings
- [ ] **R.2 Sleeves:** positions owned per strategy, a `manual` sleeve, sells and stops per sleeve, reconciliation across sleeves
- [ ] **R.3 Budgets:** per-strategy capital in the risk gate, under the account limits and the mandate
- [ ] **R.4 Netting:** intents per cycle, priority order, exits first, crossed orders flagged
- [ ] **R.5 Combined strategies:** `ranked_momentum_llm_review_v1`, the LLM may only veto
- [ ] **R.6 Scheduler and dashboard:** jobs and views from the registry

### Phase L: Live rollout

The tooling is built (PR #27; manual approval and the protection gate in #29). Running it is an operator step against the
paper broker, then the real broker.

- [x] **Drill report:** `python -m trading_platform_api.ops.drill` and `GET /live/drill`
  judge each trading day against the runbook's pass criteria and count the
  streak. The count restarts after an approved parameter change.
- [x] **Reply journal:** the live gateway records each new reply shape, and
  each reply missing a field the parser relies on, for orders, exits, cancels,
  approvals and trade history. `python -m trading_platform_api.broker.mcp.reply_check` and
  `GET /live/replies` report what is verified.
- [x] **Live-model figures:** `GET /live/model-checks` gives the evidence gate's
  pass rate and cited share, and how often the desk and triage hit the
  tool-round cap. Every desk answer and diagnosis now records its tool rounds.
- [x] **Manual approval with auto-submit off:** `POST /orders/proposals/{id}/approve`
  is a person's approval (`approved_by`, recorded in the audit log), so it works
  with `TRADING_PLATFORM_ALLOW_AUTO_SUBMIT` off. Before, the flag blocked it too,
  so no live order could be placed. The flag now covers only approvals the
  platform makes by itself. An approval needs reviews from the last hour
  (`TRADING_PLATFORM_MAX_REVIEW_AGE_MINUTES`), since a person may approve long
  after the cycle ran.
- [x] **Protection review on every path:** the execution policy, and so every
  approval, needs an approved protection review, and `submit` checks it again.
  Before, only the scheduled cycle stopped on it; the direct API path could skip it.
- [ ] **Run the dry-run drill**: ten passing trading days on the paper broker
  ([dry-run-drill.md](dry-run-drill.md)).
- [ ] **A week of small manual live orders**, including a cancel, an exit order
  and a closed trade, until `reply_check` reports every tool verified. The
  Robinhood agent account is unfunded, so no real order has been placed yet.
- [ ] **Evidence gate, desk and triage on a live model:** read `/live/model-checks`
  after the drill. Tests so far use a scripted model.
- [ ] **Dynamic specialists proven.** Stays off until a live-model eval on the
  golden set beats the fixed graph.
- [ ] **Decide on auto-submit** (`TRADING_PLATFORM_ALLOW_AUTO_SUBMIT`). Only after
  all of the above.

### Verified by hand in this environment (2026-12-07, Windows 11)

These were checked once on this machine. CI runs neither.

- [x] **Docker stack** (Docker Desktop 25.0.3). `docker compose build` builds the
  api, worker and web images, and `docker compose up` runs all three. The API
  turns healthy, the dashboard serves its page, and a state-changing request
  returns 401 without the API token and 200 with it. A task queued through the
  API is completed by the worker container, so the shared database volume works.
  Not covered: Linux hosts (create the sign-in folder first, see README.md) and a
  live broker inside the containers.
- [x] **A real OS keychain.** `test_keyring_integration.py` writes the refresh
  token to Windows Credential Manager through the real backend, reads it back,
  rotates it, deletes it, and checks that a missing entry asks you to sign in
  again. No entry is left behind. It is an `integration` test, so CI skips it:
  run `pytest -m integration packages/trading-platform/tests/test_keyring_integration.py`
  after `pip install keyring`. macOS Keychain and Linux Secret Service are untested.
- [x] **Dashboard dependencies.** `npm audit fix` cleared the critical Next.js
  advisory and the nanoid, sharp and source-map-js ones.

### Known limits (accepted for now)

- **Two npm advisories remain in the dashboard** (one high, one moderate). Both
  are in packages pinned inside Next.js 15, such as its bundled postcss, and
  clear only with a breaking Next.js major upgrade (`npm audit fix --force`).

- **London (`.L`) symbols and a US share class L can't be told apart.** Both use
  letters, so a ticker ending `.L` is scored against the FTSE. Pass an explicit
  benchmark for a US class L.
- **Entity graph links from news are keyword matches.** A news link's tag
  (supply, customer, partner, competitor) comes from words near the mention, not
  from reading the article. The graph covers only companies with stored
  documents. A golden-case replay sees only that case's own documents, so its
  entity links are thinner than a live run's.

- **The gate checks figures, not reasoning.** A claim with correct numbers and a
  wrong conclusion passes; the golden evals measure conclusions.
- **The golden set starts empty.** Cases come only from decisions settled or
  closed on this platform. A replay is only as fixed as the model: a live model
  at a non-zero temperature can answer differently.
- **Replays see less than live runs.** They read the copied bars, news and
  fundamentals only; tools backed by other vendors report "unavailable". Triage
  replays serve only the tool results the original diagnosis recorded.
- **Triage costs tokens per incident** unless `TRADING_PLATFORM_TRIAGE_AUTO=false`.
- **Evals share the daily token budget.** A large eval run early in the day can
  leave too little for the scheduled cycle.
- **Concurrent runs can overshoot the budget together.** Each run reads the
  day's spend once when it starts; `tokens_spent_today` scans at most the
  newest 10,000 runs.
- **Fundamentals history starts now.** Snapshots exist only from the first
  ingestion; earlier dates get the live answer withheld.
- **Early closes** (day after Thanksgiving, Christmas Eve) aren't modelled; the
  scheduler's times fall before them, so nothing is missed.
- **The LLM cost** in the daily review uses one blended rate per million tokens.
- **Secrets inside containers** stay in the mounted credentials file; the
  keychain option doesn't reach into containers.

### Left out on purpose

See [implementation-plan.md §6](implementation-plan.md#6-left-out-on-purpose):
crypto, extended-hours and dollar-amount orders (options are now Phase O); Robinhood banking and
credit-card tools; social posting; prompt localisation.
