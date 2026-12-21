# Quant Agent Trading Platform

Live equity submissions require an [operator trading mandate](docs/trading-mandate.md)
with unexpired consent for the selected account. See the
[emergency halt runbook](docs/trading-halt.md) for stop and recovery procedures.


LLM-assisted quant trading platform with a deterministic trading core and a Robinhood Agentic Trading execution boundary.

The platform coordinates trading agents through:

- registration and identity
- heartbeat/task polling
- immutable signal/order records
- server-side price and risk authority
- background workers
- replayable paper-trading and scoring

The platform reconciles live positions against Robinhood orders and fills.

## How it works

Each trading day the worker runs one cycle per watchlist (`pipeline.run_cycle`):

```text
portfolio sync
-> data ingest
-> live safety check (stops the cycle on errors)
-> research graph per symbol (LLM agents, evidence-checked)
-> bridge: rating -> bounded order proposal, sized in code
-> risk review -> protection review -> broker review -> execution policy
-> stop: at the policy for a person's approval when auto-submit is off (live
   brokers), or at approved_for_execution; only an explicit submit places it
-> reconcile against the broker
```

A deterministic long-only momentum strategy runs beside the LLM research, with
paper replay, backtests and score cards.

LLM agents may research, propose and explain. They never size an order or call
the broker: code sizes every order, every gate is code, and the cycle never
submits. The phases built so far, and what is still open, are in
[docs/status.md](docs/status.md).

## Layout

Every package lives under [packages/](packages/README.md), each with its own README:

- [Trading platform package](packages/trading-platform/README.md) is all the Python:
  the API, the worker (see [Run Worker](#run-worker)), the shared implementation, the
  tests and the Dockerfile for both services.
- [Dashboard](packages/web/README.md) is the Next.js operator interface.
- [Design and operations docs](docs/) cover the platform as a whole.

The plan is [docs/implementation-plan.md](docs/implementation-plan.md), and
[docs/status.md](docs/status.md) tracks what is done and what is not.

## Run Backend

Requires Python 3.11 or newer (the research layer uses `datetime.UTC` and `StrEnum`).

```bash
py -3.13 -m venv .venv
.venv\Scripts\activate
python -m pip install -e "./packages/trading-platform[test]"
python -m pytest packages/trading-platform
python -m uvicorn trading_platform_api.main:app --reload
```

By default the API stores durable state in:

```text
data/trading_platform.db
```

Override it with:

```bash
set TRADING_PLATFORM_DB_PATH=C:\path\to\platform.db
```

Allowed browser origins default to `http://localhost:3000` and `http://127.0.0.1:3000`. Override them with:

```bash
set TRADING_PLATFORM_CORS_ORIGINS=http://localhost:3000,http://127.0.0.1:3000
```

State-changing requests (anything but GET/HEAD/OPTIONS) need a bearer token once
one is set; with a live broker configured and no token, the API refuses them:

```bash
set TRADING_PLATFORM_API_TOKEN=a_long_random_string
```

The dashboard sends the token stored in the browser under
`localStorage.tradingPlatformApiToken` (or `NEXT_PUBLIC_API_TOKEN` in local
development). Reads stay open, so bind the API to localhost or put it behind a
proxy that authenticates if positions and orders are sensitive.

The broker adapter defaults to the local mock gateway. To route API and worker broker calls through Robinhood MCP:

```bash
set TRADING_PLATFORM_BROKER_GATEWAY=robinhood_mcp
set ROBINHOOD_MCP_ENDPOINT=https://agent.robinhood.com/mcp/trading
set ROBINHOOD_MCP_TOKEN=your_token_here
```

The transport speaks MCP Streamable HTTP: it runs the `initialize` handshake,
keeps the `Mcp-Session-Id`, reads JSON or event-stream replies and renews an
expired session. In place of a static token, sign in once in your browser:

```bash
python -m trading_platform_api.broker.mcp.login
```

It finds Robinhood's OAuth server from the MCP endpoint, registers this app as a
public client, opens Robinhood's sign-in page (you sign in there; the command
never sees your password) and saves the refresh token, client id and token URL
to `~/.quant-agent-trading-platform/robinhood_mcp.json`, outside the repository.
The API and worker read that file when `TRADING_PLATFORM_BROKER_GATEWAY=robinhood_mcp`
and no token is set, refresh access tokens from it and write rotated refresh
tokens back. Afterwards it runs the tool check below. Use `--path` (or
`ROBINHOOD_MCP_REFRESH_TOKEN_PATH`) to keep the file elsewhere and `--no-browser`
to print the sign-in URL instead of opening it. The settings
`ROBINHOOD_MCP_OAUTH_TOKEN_URL`, `ROBINHOOD_MCP_CLIENT_ID` and
`ROBINHOOD_MCP_REFRESH_TOKEN` still override the file.

To keep the refresh token in the OS keychain (Windows Credential Manager, macOS
Keychain, Secret Service on Linux) instead of the file, install `keyring` and set
`TRADING_PLATFORM_SECRET_STORE=keyring` before signing in. The file then holds
only the non-secret fields and a marker; rotated tokens go back to the keychain.

The adapter trades only in the one Robinhood account opened to agents
(`agentic_allowed` in `get_accounts`); set `ROBINHOOD_MCP_ACCOUNT_NUMBER` to pin it.
Any `order_checks` alert in Robinhood's review (such as not enough buying power)
blocks the order. When Robinhood requires customer approval, `place_equity_order`
sends the order to the Robinhood app to approve; the order sync shows it as pending
until the approved order appears. Each placement carries the proposal id as
`ref_id`, so a retried call cannot place twice.

**Broker-held exits.** When a buy with a protection plan fills, the order sync
places a one-cancels-the-other exit at the broker: a take-profit limit and a
stop-loss for the whole filled shares, so the stop keeps working while the
platform is down. A plan with only a stop gets a take-profit the same distance
above the fill (`TRADING_PLATFORM_PROTECT_REWARD_RISK`, default 1). Prices are
checked against Robinhood's OCO rules before sending (take-profit above stop,
$0.10 apart, each 0.25% from the price). A sell proposal cancels the symbol's
exits first. Turn this off with `TRADING_PLATFORM_AUTO_PROTECT=false`. The mock
and paper brokers hold exits too; paper fills them against stored bars.
See `GET /broker/exits`, `POST /broker/exits/place` and `POST /broker/exits/sync`.

**Approvals and unknown orders.** `GET /broker/approvals` lists orders waiting
for you in the Robinhood app. The worker task `broker.decline_stale_approvals`
declines any pending longer than `TRADING_PLATFORM_MAX_APPROVAL_AGE_MINUTES`
(default 30). Agent-initiated Robinhood orders that no proposal accounts for
(`GET /broker/agent-orders/unknown`, looking back
`TRADING_PLATFORM_AGENT_ORDER_LOOKBACK_DAYS`) fail the live safety check.

**Realized results.** `GET /broker/realized-results?refresh=true` (or the
worker task `broker.realized_results`) pulls realized P&L and closed trades from
Robinhood and attributes each trade to the strategy whose proposals made it.
Strategy score cards then show `broker_realized_gain`, `broker_trade_count` and
`broker_win_rate` next to the backtest numbers; they are reported, not scored.

**Research data.** With a Robinhood sign-in, Robinhood also serves research
data (switch it off with `TRADING_PLATFORM_DISABLED_VENDORS=robinhood`): daily
bars as the last OHLCV fallback (index tickers such as `^GSPC` read index
values), and agent tools for earnings history, reported financials, analyst
ratings, politician trades and server-side technical indicators. All are
point-in-time: financials wait 45 (quarterly) or 90 (annual) days after the
period ends, earnings show results only once reported, politician trades only
once disclosed, and today-only data (ratings, fundamentals) is withheld for past
dates.

Before trusting the adapter with orders, check that the server offers every
tool it calls (this lists tools and calls none):

```bash
python -m trading_platform_api.broker.mcp.check
```

For a dry-run drill, the paper gateway fills orders against stored daily bars
(ingest them with `market_data.ingest_bars`) and keeps its book in a JSON file
next to the database:

```bash
set TRADING_PLATFORM_BROKER_GATEWAY=paper
set TRADING_PLATFORM_PAPER_STARTING_CASH=100000
```

A buy limit fills on the first bar dated on or after the order day whose low
reaches the limit, at the lower of the open and the limit (sells mirror this);
an order that does not fill on that bar expires. Fills ignore volume and queue
position, so treat paper results as optimistic.

Vendor ingestion stores historical OHLCV on its as-traded basis for paper
fills. Research reports adjust for splits reported by the source through the
analysis date. Research returns exclude cash dividends. When refreshing a
symbol with older stored prices, ingestion backfills that symbol before
switching its price basis. If the vendor cannot supply all older dates, the
refresh reports an error and keeps the stored series intact. When uploading
bars for a migrated symbol, set `price_basis` to `as_traded` and provide
`split_ratio` on split dates if known.

## Research LLM

The research agents use Anthropic models by default:

```bash
set ANTHROPIC_API_KEY=your_key_here
set TRADING_PLATFORM_LLM_DEEP_MODEL=claude-opus-5-5
set TRADING_PLATFORM_LLM_QUICK_MODEL=claude-sonnet-5-5
```

`TRADING_PLATFORM_LLM_PROVIDER=scripted` runs the agents on a keyless scripted
model that always answers Hold, for dry runs and tests. Other settings:
`TRADING_PLATFORM_LLM_MAX_TOKENS`, `..._TEMPERATURE`, `..._MAX_RETRIES`,
`..._TIMEOUT_SECONDS`, `..._EFFORT`, `..._BASE_URL`.

Other supported providers include `google`, `azure`,
`bedrock`, `openai`, and the OpenAI-compatible hosts (`xai`, `deepseek`, `qwen`,
`glm`, `minimax`, `openrouter`, `mistral`, `kimi`, `groq`, `nvidia`, `ollama`,
`openai_compatible`). Install their LangChain packages with
`python -m pip install -e "./packages/trading-platform[providers]"` and set the provider's key
(for example `GOOGLE_API_KEY`). `..._EFFORT` maps to Google's thinking level and
OpenAI's and DeepSeek's reasoning effort. DeepSeek takes `none` (thinking off),
`minimal`, `low`, `medium`, `high`, `xhigh`, `ultra` and `max`; any other value is
left out with a warning.

For DeepSeek V4.1 Flash, set `TRADING_PLATFORM_LLM_PROVIDER=deepseek`,
`DEEPSEEK_API_KEY`, and `deepseek-flash` as the deep and quick models. That name
is DeepSeek's alias for its latest Flash model; the older `deepseek-v4-flash`
name is still accepted and routed to the same model.

Two guards bound what a run can spend. `TRADING_PLATFORM_LLM_DAILY_TOKEN_BUDGET`
(unset by default) stops a run once the day's tokens, counted across all runs
created that UTC day, reach it, and refuses new runs until the next day.
`TRADING_PLATFORM_LLM_MAX_RUN_SECONDS` (default 1800) stops a run that is still
calling the model after that long. Each run records its token totals and SHA-256
digests of every prompt and response under `usage`.

Every tool result a research run receives is kept as numbered evidence (`E1`,
`E2`, ...) and shown to the model with its id. The Portfolio Manager lists the
claims its decision rests on, each citing evidence ids, and code checks every
figure in a claim against the evidence it cites. A decision with no claims, too
few cited claims (`evidence_min_cited_share`, default 0.8, a research parameter;
env `TRADING_PLATFORM_EVIDENCE_MIN_CITED_SHARE`), or a figure its evidence
doesn't contain is held: the bridge creates no proposal. Set
`TRADING_PLATFORM_EVIDENCE_GATE=false` to record the check without holding. The
AI Desk and the run report show each claim and its evidence.

Research settings are governed like strategy parameters. The research
strategy `llm_multi_agent_v1` accepts `deep_model`, `quick_model`, `analysts`,
`analyst_selection`,
`max_debate_rounds`, `max_risk_rounds`, `max_tool_rounds` and the bridge's
`target_notional`, `overweight_fraction`, `underweight_fraction`,
`limit_price_buffer_pct`, `max_entry_deviation_pct`, `default_max_loss_pct` and
`max_stop_distance_pct`, the gate's `evidence_min_cited_share`, and the agent
credit settings (`credit_mode` and the `credit_*` numbers, see
[Agent credit](#agent-credit)). Propose a change (`POST /strategy-parameters/changes` or
the `parameters.propose_change` task); it applies only once approved. Unknown
keys and out-of-range values are rejected, and an active snapshot can't be
created directly. Each research run and bridge plan records the
`parameter_snapshot_id` it used; without one, the env settings apply.

A research setting change is approved only with a golden-set eval of its own
parameters. `research.mine_golden_cases` (payload: optional `threshold`, default
0.02, and `per_selection`, default 10) turns decisions whose outcome is known
into candidate cases: settled decisions (alpha against the benchmark) and
realized broker trades of the research strategy. It picks clear wins, clear
losses and Holds that missed a move, skips moves under the threshold, and
copies the stored bars, news and fundamentals the agents could see on the date
into each case. Approve or reject candidates (`POST /research/golden/{id}/approve`
or `/reject`); only approved cases are replayed. `research.eval` replays the set
with the active parameters, a `parameters` object, or a proposed change's
(`change_id`), reading only each case's copied data, and records hit rate, mean
alpha per rating, the evidence gate's pass rate and tokens. An eval of a change
is attached to it; `GET /strategy-parameters/changes/{id}/eval` shows it next to
the active settings' latest eval, and `GET /research/evals/compare?base=&candidate=`
lines two evals up case by case. The dashboard's Evals tab does all of this.
Eval runs are never settled into decision memory or proposed as orders, and
they are left out of `GET /research/runs` unless `include_evals=true`. Their
tokens count against the daily token budget like any run, so run a large eval
after the day's cycle. An eval counts for an approval only if every case ran.

`analyst_selection` is `fixed` (the default: every approved analyst runs) or
`dynamic`. With `dynamic`, a planner on the quick model reads a short brief of
the symbol on the trade date (its 20-day move and volatility, the past week's
headlines, the latest fundamentals date). It picks which approved analysts run
and how many tool rounds they get. It can only narrow the approved setup (or a
task's own analyst list), so the analysts' cost never grows; the planner's call
is a small added cost. If the planner fails, the whole setup runs. Each run
records the plan, and the AI Desk shows it. Turning `dynamic` on needs more
than an eval: the eval must beat an eval of the active fixed settings on the
same golden cases, with a higher mean directional alpha and no lower hit rate or
evidence-gate pass rate.

## Triage of the platform's own failures

A failed worker task, a live-safety error (a position mismatch and unknown agent
orders get their own kinds), or a broker rejection (an order rejected or failed,
a declined broker review, a failed submit) opens an incident. The worker scans
for these after every batch, and every safety check records its errors. Repeats
of the same problem share an incident while it is open. Each new incident
queues `triage.diagnose`, unless `TRADING_PLATFORM_TRIAGE_AUTO=false`.

The triage agent reads the audit log, task records, proposals, broker orders,
stored bars and documents, the safety report, and the worker log
(`TRADING_PLATFORM_WORKER_LOG`, which the worker also writes to). It names a
likely cause from a fixed set of categories and one next step, such as
re-ingesting bars, signing in to Robinhood again or cancelling a stale order.
Its claims cite numbered evidence and are checked like the Portfolio
Manager's. It changes nothing; the operator acts. Diagnoses use the deep
model and count against the daily token budget.

The dashboard's Triage tab lists incidents with their diagnosis and evidence.
From there you can ask about something that looks wrong (`POST /incidents`),
diagnose an incident again, and resolve it with the confirmed cause
(`POST /incidents/{id}/resolve`). A resolved incident that was diagnosed becomes
a candidate triage case. Approved cases are replayed by `triage.eval` (or
`POST /triage/evals`) on the tool results the agent saw, scoring whether it
names the confirmed cause.

## Ask the desk

The dashboard's Ask tab takes questions about what the platform did, such as
"why did we buy NVDA on the 3rd?" (`POST /desk/questions`). The desk agent reads
stored research runs (decision, debate, analyst reports), proposals with their
risk and broker results, broker orders, positions, scored outcomes and the audit
log, and answers with claims that cite what it read. The claims are checked like
the Portfolio Manager's, and the tab shows the check next to the answer. It only
reads. Answers use the deep model and count against the daily token budget;
questions and answers are kept (`GET /desk/questions`).

## Agent credit

Agents earn credit for calls that prove right and lose it for wrong ones. The
post-close `research.settle_decisions` task scores each settled decision and
closed trade in code and posts it to an append-only ledger per role, agent and
model. From that record the platform keeps a reliability score and a tier
(Trusted, Standard, Watch, Probation). `GET /agents/credit` is the leaderboard,
`GET /agents/credit/ledger?key=...` a key's entries, and the dashboard's Credit
tab shows both.

The research parameter `credit_mode` sets how far credit reaches, and each step
is an approved change:

- `off`: nothing is posted.
- `observe` (the default): the ledger and score only.
- `prompt`: each scored agent sees its own record in its prompt, and the
  Portfolio Manager sees the analysts'. Approval needs a golden-set eval no worse
  than one without the records.
- `size`: the tier multiplies a buy's target notional. Watch proposals need a
  person's approval, and on Probation the bridge makes no buys. A lower tier
  applies at once; a higher one waits for `POST /agents/credit/tiers/approve`.
  Approval needs 40 trading days of credit history.

The design is in [docs/agent-credit.md](docs/agent-credit.md).

## Research from the command line

```bash
python -m trading_platform_api.cli analyze AAPL --date 2025-01-02 --out reports
python -m trading_platform_api.cli backtest AAPL --start 2025-01-01 --end 2025-02-28 --every 5
python -m trading_platform_api.cli runs
python -m trading_platform_api.cli report <run_id>
```

Runs are stored like any other research run. `GET /research/runs/{id}/report`
serves the same markdown report, and the dashboard links to it.

Research data comes from Yahoo plus, where available, SEC EDGAR (statements as
filed, so historical runs see the fundamentals known then), Alpha Vantage
(`ALPHA_VANTAGE_API_KEY`: fallback bars, fundamentals and an archive of dated
news), FRED (`FRED_API_KEY`: macro series), Polymarket (live event odds),
StockTwits and Reddit (for the sentiment analyst; `TYPESAFE_API_KEY` screens
off-topic posts). Switch any off with `TRADING_PLATFORM_DISABLED_VENDORS`, and
reorder a data kind with e.g. `TRADING_PLATFORM_STATEMENT_VENDORS=sec_edgar,yfinance`.
Set `SEC_EDGAR_USER_AGENT` to your own name and email, as SEC asks.

`market_data.ingest_news` and `market_data.ingest_fundamentals` (payload:
`symbols`) store dated news articles and fundamentals snapshots (the Yahoo
overview plus SEC EDGAR statements as filed). The news and fundamentals tools
read stored documents first, and only those published by the run's date: a
replay of a past date sees the snapshot fetched by then instead of having
today-only fundamentals withheld. The scheduler queues both after the close for
the watchlist, so the history grows each trading day.

`TRADING_PLATFORM_RESEARCH_CHECKPOINTS=1` makes runs resumable: a run that
fails part way continues from its last finished step on the next attempt with
the same symbol, date and settings. Decisions are scored against the index of
their exchange (SPY for US tickers; override with `TRADING_PLATFORM_BENCHMARK`).

## Run Worker

```bash
python -m trading_platform_api.ops.worker_service
```

The database stores one automation level. Read it at `GET /automation` and inspect
current blockers at `GET /automation/breakers`. Send an authenticated
`POST /automation/level` with `{"level":"propose","approved_by":"operator name"}`
to enable scheduling. Every increase needs a named approver. Use
`{"level":"manual"}` to stop scheduling. Workers recheck queued jobs at dispatch.
On first use an absent or invalid legacy `TRADING_PLATFORM_ALLOW_AUTO_SUBMIT`
setting selects `manual`. Either explicit boolean selects `propose` because the
old flag supplies no named approval. Later environment changes have no effect.

`propose` skips the 09:35 execution job. Only the paper gateway can submit
automatically. Live trading continues to require manual approval and submission.

To enable paper submission for the research cycle, use one database, one paper
book and the same mandate in the API and worker. Set positive `max_daily_loss`
(dollars), `max_drawdown` (fraction up to 1), `max_auto_order_notional` and
`max_auto_daily_notional` (dollars) in the mandate before startup. Both
notional limits must be at most `TRADING_PLATFORM_MAX_REVIEWED_NOTIONAL`.

1. Inspect `GET /strategies/registry`. The paper permission starts off.
2. Send an authenticated `POST /strategies/registry/llm_multi_agent_v1/mode`
   with `{"mode":"paper","auto_approve":true,"approved_by":"operator name"}`.
   This permission only controls automatic orders from the research bridge.
   Send `{"mode":"paper","auto_approve":false,"approved_by":"operator name"}` to revoke only automatic approval. Setting the mode to off also stops strategy runs.
3. Raise `POST /automation/level` to `auto` with a named approver before
   the cycle. New paper proposals need a passing evidence gate, Standard or
   Trusted Portfolio Manager credit, fresh reviews and eligible protection.
   Keep the review age positive. Proposal creation bounds the age of all reviews.

The worker processes automatic approvals exits first. It checks the gates again
and reserves quantity times limit price against the New York daily cap before
sending. Cancelled and uncertain dispatches still consume the cap. Refusals
appear in the audit log and configured notifications. A person can reapprove
a held paper proposal for manual submission. Manually approved orders stay manual.

A breaker lowers `auto` to `propose`, writes an audit event and alerts the
configured email channel. Recovery needs another named raise. Breakers cover
two consecutive failed research or proposal cycles, a 20 percentage point
evidence pass-rate drop over ten runs against the trailing 20 days, high
incidents, safety failures, unknown orders, reconciliation mismatches and
mid-session worker recovery. Loss checks use observed equity including open
positions, relative to the last prior New York day mark (initially the first
sample) and the peak over 20 trading sessions. Transfers affect these figures.
Monitoring samples equity during auto operation. The trading halt still takes
precedence.

Start the scheduled worker with a research watchlist. For a paper drill, use
the same paper broker, database and paper book settings as the API.

```bash
set TRADING_PLATFORM_BROKER_GATEWAY=paper
set TRADING_PLATFORM_WATCHLIST=AAPL,MSFT
python -m trading_platform_api.ops.worker_service --schedule
```

The schedule uses New York time.
The worker can decline stale approvals, place protective exits after fills and
halt trading on reconciliation problems. Use one worker to process the queue.

| When | Work |
|---|---|
| 08:30 | Check worker liveness, safety and quality for each watchlist symbol. With a watchlist, decline stale approvals. |
| 08:45 | Rank candidates and reserve research slots for holdings and pinned symbols first. |
| 09:00 | Research the saved daily list. |
| 09:35 | In `auto`, submit eligible paper approvals, exits first. |
| 09:45 through close, every 15 minutes | Sync orders, reconcile fills, maintain protective exits, audit unknown orders and scan incidents. |
| Close + 30 minutes | Refresh candidate and SPY bars, ingest watchlist documents, collect realized results, settle decisions and generate the daily review. |
| Saturday 10:00 | Run the retrospective, evaluate bounded changes and review discovery performance. |
| First trading day at 08:30 | Apply supported tier reductions and queue raises for approval. |

The Automation view shows the current level, blockers, research lists and
weekly results. Set `TRADING_PLATFORM_DISCOVERY_UNIVERSE` to a comma-separated
symbol list in the worker to expand beyond holdings and the pinned watchlist.
Until Q.5 supplies the universe, this also opts into post-close event, news,
social and disclosure collection. Configure vendor access and
`SEC_EDGAR_USER_AGENT` for SEC data. Missing feeds reduce signal coverage.
Form 4 filings indicate activity without inferring trade direction.

With prefix `TRADING_PLATFORM_DISCOVERY_`, defaults are `MAX_SLOTS=10`,
`INITIAL_TOKENS=300000` per run until usage is available, `PRELIST_SIZE=100`,
`COOLDOWN=5`, `TOP_K=30`, `SWAPS=5` and `MIN_DAYS=5`. The token budget
can reduce the daily slots. The weekly review scores five-session excess
returns over SPY for the entire screen, including unselected candidates.

Use `TRADING_PLATFORM_PRE_OPEN_TIME` and `TRADING_PLATFORM_POST_CLOSE_TIME` to
change cycle and settlement times. The default settlement moves from 16:30 to
13:30 on half days. Use `TRADING_PLATFORM_MARKET_CLOSED_DATES` for extra closures
and `TRADING_PLATFORM_EARLY_CLOSE_DATES` for additional 13:00 closes
(comma-separated YYYY-MM-DD dates). Only the current monitor interval is queued.
Expired intraday tasks are skipped. An empty watchlist leaves monitoring and
reviews enabled. Weekly and monthly reviews make no changes to parameters or tiers.

### Operator email notifications

Notifications are off by default. To enable outbound email, set the following
in the polling worker environment and restart the worker. Supply the SMTP
password through your secret manager. Use an SMTP server with implicit TLS.

| Worker variable | Value |
|---|---|
| `TRADING_PLATFORM_NOTIFICATIONS` | `email` or `off` |
| `TRADING_PLATFORM_DASHBOARD_URL` | HTTPS origin only, e.g. `https://dashboard.example.org` |
| `TRADING_PLATFORM_SMTP_HOST` | SMTP hostname |
| `TRADING_PLATFORM_SMTP_PORT` | Defaults to `465` |
| `TRADING_PLATFORM_SMTP_USER` | SMTP login |
| `TRADING_PLATFORM_SMTP_PASSWORD` | SMTP password |
| `TRADING_PLATFORM_EMAIL_FROM` | Sender address |
| `TRADING_PLATFORM_EMAIL_TO` | One operator address |

Separate background loops check every 30 seconds for dashboard and broker
approvals, failed safety checks, halt changes and daily reviews. Broker
deadlines use the earlier of the reported expiry and the stale-approval
cutoff. Dashboard order deadlines follow the review age limit. A missing
deadline is reported explicitly. Only the dashboard and broker app handle
approvals. Messages exclude account identifiers, raw replies, notes and
credentials. The dashboard link does not include a token.

Run one polling worker per database. Current approvals and halt state are
checked on startup. Audit events have a 24-hour catch-up window. Delivery
progress persists in SQLite. A failed send retries on the next poll while
the alert is still relevant. A crash after SMTP acceptance but before saving
progress can duplicate a message. The worker log reports configuration and
delivery failures. Email is unavailable when the worker is down.

### Worker heartbeat and recovery

Run one polling worker per database. The worker records its heartbeat on each
poll. `GET /worker/liveness`, the dashboard and daily review report its state.
The default stale threshold is 300 seconds. Set
`TRADING_PLATFORM_WORKER_STALE_SECONDS` above the expected batch time and poll
interval. Long-running tasks can delay the heartbeat. A scheduler-only
`--tick` or an API batch does not refresh it.

A restart or stale polling gap requires order reconciliation before another
research cycle. The first start also reconciles existing submitted orders,
protective exits and uncertain dispatches. On failure, cycles remain pending
and the worker retries every 30 seconds while other tasks can run. Check the
worker log and reconcile missing receipts or uncertain orders against the
broker. This does not release trading halts or resubmit orders. Expired
intraday tasks still skip after recovery.

To drive the schedule from cron or Windows Task Scheduler instead, run the
worker without `--schedule` and have the outside scheduler run this every few
minutes. It queues the jobs that are due and exits; each job is queued once per scheduled slot:

```bash
python -m trading_platform_api.ops.worker_service --tick
```

The daily review reports the day's realized gain from the last recorded broker
results (`broker.realized_results`) and the day's LLM tokens. Set
`TRADING_PLATFORM_LLM_USD_PER_MILLION_TOKENS` to a blended rate to also see a
dollar cost.

Outside automatic paper execution, a cycle stops at the execution policy for manual approval. A person
approves through `POST /orders/proposals/{id}/approve` (optional body
`{"approved_by": "name"}`; the audit log records it, and approvals from the
dashboard, which sends no name, are recorded as `operator`). A manual approval
skips only that one check. The reviews must be recent: past
`TRADING_PLATFORM_MAX_REVIEW_AGE_MINUTES` (default 60; 0 turns it off) run the
risk, protection and broker reviews again before approving. Every approval, manual or automatic, needs approved risk,
protection and broker reviews, and `TRADING_PLATFORM_MAX_REVIEWED_NOTIONAL`
(default 1000) caps the notional either one approves.

For a one-shot batch useful in local checks:

```bash
python -m trading_platform_api.ops.worker_service --max-iterations 1 --poll-interval 0
```

`research.backtest` replays the research graph on past dates (payload:
`symbols`, `start_date`, `end_date`, `every_n_days`, optional `analysts`;
at most 200 runs), settles each decision against SPY over five trading days,
and stores a `llm_multi_agent_v1` backtest with per-rating hit rate and alpha.
`strategy.score_backtests` displays its directional hit rate as an unranked
entry. Return, drawdown, and rank apply to backtests that simulate a portfolio.
Each cell costs one full set of model calls, so start with a small grid.

The durable worker understands these task kinds:

```text
portfolio.sync
execution.submit_approved
broker.reconcile_submitted
broker.realized_results
broker.audit_agent_orders
broker.decline_stale_approvals
observation.record
observation.update
live.safety_check
protection.review
protection.place_exits
protection.sync_exits
daily_review.generate
parameters.propose_change
parameters.approve_change
market_data.ingest_bars
market_data.ingest_news
market_data.ingest_fundamentals
market_data.ingest_relations
research.analyze
research.propose
research.settle_decisions
research.backtest
research.mine_golden_cases
research.eval
triage.scan
triage.diagnose
triage.eval
pipeline.run_cycle
market_data.quote_snapshot
market_data.tradability_check
market_data.quality_check
quant.momentum_proposal
backtest.momentum
strategy.score_backtests
```

## Validation and safety checks

Strategy Scores shows a one-sided randomization p-value (999 seeded draws),
a 95% percentile bootstrap Sharpe interval and positive test windows out of
three expanding-history folds. The starter momentum replay uses next-session
limits and marks its open position at the final close. A single entry
remains unproven. Research replays shuffle ratings within
each symbol and report unannualized directional alpha diagnostics by decision
date. These overlapping observations cannot establish portfolio performance.

Observation promotion requires a matching `follow_up.backtest_id`, multiple
round trips, no simulation limitations, p at most 0.05, a strictly positive
Sharpe interval and a majority of profitable test windows. Legacy scores
remain unproven. Golden evaluation also asks the deep model eight fixed
data questions. Rerun older evals before approving a change. Summary and
thesis figures must match inline citations or evidence from grounded claims.

`GET /market-data/availability/{symbol}` reports field timing for bars, or
for stored documents with `?kind=news` and other document kinds. Source
publication times are verified, session and snapshot rules are assumed,
and incomplete provenance is unknown. Score cards warn about unknown inputs.

Daily Reviews reports volatility shares over up to 60 common returns and
account-equity drawdowns from saved reviews, including any open episode.
A convergence flag requires mean pairwise watchlist correlation of at least
0.70 over 20 returns and a rise of at least 0.15 versus the preceding 20
to 40 returns. These figures are descriptive.

`GET /broker/capabilities` reports adapter support. Run the MCP tool check
above to compare the configured server with the live adapter. Proposals
default to `instrument=equity`. Options and CN equities are unsupported.
Adapter support never grants permission to submit.

## US momentum simulation

`POST /backtests/ranked-momentum` reads stored session bars only. Supply
`start`, `end` (YYYY-MM-DD) and optionally `symbols`, `starting_cash`,
`top_n`, `min_price`, `max_volatility` and `costs`. Load SPY and at least
253 prior sessions for each candidate. The first trading day of each month
uses the preceding close, ranks the most liquid 500 names above $5 by
12-1 momentum and targets equal weights in the top decile. Orders are
limited by risk caps and available cash. Unfilled day balances expire.

Both momentum backtests and ordinary paper orders use 5 basis points by
default. For a backtest, set `costs` to e.g.
`{"model":"volume_share","participation":0.025,"price_impact":0.1}`.
Limits bind the fill price. Residual impact is booked as a fee. A zero-volume
bar cannot fill. Features adjust for known splits through the signal date.
Trades keep their original prices, holdings change units at a split and the
final valuation is a mark. Turnover is gross traded value divided by starting
equity. Dividends are excluded. Compare with SPY and mean same-window
starter-strategy return. Stale marks, insufficient completed positions or
uncontrolled survivorship prevent promotion.

Use `POST /quant/ranked-momentum/shadow?day=YYYY-MM-DD` with a universe
configuration to preview a rebalance against a synced account. It places no
orders. The paper route `POST /quant/ranked-momentum/paper` requires
`agent_id` and `backtest_id` query parameters, a mandated paper account, registry approval for a matching proven run,
allocated capital and the current first session. It creates individual
proposals for normal review. Survivorship
control requires verified, sourced US `universe_membership` documents
(JSON symbol lists on each signal date), historical bars and verified
delisting evidence. Supplying a handpicked symbol list remains uncontrolled.

Add `restricted_symbols` to the mandate for symbols barred on both ordinary
buys and sells. Existing protective exits remain available. Opening buys
must fit cash and equity including outstanding reservations regardless of
margin buying power.

## Run Frontend

```bash
npm --prefix packages/web ci
npm --prefix packages/web run dev
```

The dashboard expects the API at:

```text
http://localhost:8000
```

Override it with:

```bash
set NEXT_PUBLIC_API_BASE_URL=http://localhost:8000
```

## Run with Docker

`docker-compose.yml` runs the API, the worker (with the scheduler) and the
dashboard, sharing one SQLite database volume:

```bash
set TRADING_PLATFORM_API_TOKEN=<a long random string>
docker compose up --build
```

It uses the paper broker unless `.env` or the environment sets
`TRADING_PLATFORM_BROKER_GATEWAY`, and refuses to start without an API token.
Other settings (watchlist, LLM keys) go in `.env` next to the compose file. The
Robinhood sign-in folder in your home directory is mounted into the API and
worker, read-write because refresh tokens rotate; the keychain option doesn't
reach into containers, so use the file there. The dashboard's API address is
fixed when the image is built (`NEXT_PUBLIC_API_BASE_URL`, default
`http://localhost:8000`), and so is its API token: Compose builds it with
`TRADING_PLATFORM_API_TOKEN` from `.env`, so it signs requests with no manual step.
Rebuild (`docker compose up --build`) after changing the token, and clear any
token pasted into the browser earlier (`localStorage.removeItem("tradingPlatformApiToken")`
in the dashboard's console), since it takes precedence. Anyone who can load
the dashboard can read that token, so Compose binds the API and dashboard ports to
`127.0.0.1`. To reach them from other machines, set `PLATFORM_BIND_ADDRESS=0.0.0.0`
and `DASHBOARD_API_TOKEN=` (empty) in `.env`, rebuild, and paste the token into each
browser as `localStorage.tradingPlatformApiToken` instead.

On Linux, create the sign-in folder yourself before the first `docker compose up`
and give it to the containers' user (uid 10001). If it is missing, Docker creates
it owned by root, and the containers can't save a rotated refresh token:

```bash
mkdir -p ~/.quant-agent-trading-platform
sudo chown 10001 ~/.quant-agent-trading-platform
```

## Run on Kubernetes

`skaffold.yaml` and `deploy/k8s/` run the same three services on Docker Desktop's
local Kubernetes cluster, rebuilding and redeploying whichever image you change.
Once, turn on Kubernetes in Docker Desktop's settings with the **Kubeadm** cluster
type (the kind type can't see images built locally) and install Skaffold
(`winget install Google.ContainerTools.Skaffold`). Stop the Compose stack first
(`docker compose down`): it holds ports 8000 and 3000, and the dashboard always calls
the API on localhost:8000. Then, from the repository root:

```powershell
deploy/k8s/dev.ps1
```

It loads `.env`, builds the API, worker and dashboard images into the local Docker
engine (nothing is pushed), deploys them to the `quant-platform` namespace, forwards
the dashboard to http://localhost:3000 and the API to http://localhost:8000 (this
machine only), and rebuilds on every saved change until Ctrl+C, which also removes
the deployment. `deploy/k8s/dev.ps1 run` deploys once and leaves it running;
`deploy/k8s/dev.ps1 delete` removes it.

Each time it starts, the script turns `.env` into the `platform-env` Secret, reading
it as Compose does (the last value of a key wins, trailing comments are dropped), so
rerun it after changing `.env`. Set `TRADING_PLATFORM_API_TOKEN` (the dashboard is
built with it) and `TRADING_PLATFORM_BROKER_GATEWAY` (the code's default is `mock`).

The database, data cache and Robinhood sign-in file live on the `platform-data`
volume, which stays when the deployment is removed (delete it with
`kubectl delete namespace quant-platform`). With
`TRADING_PLATFORM_BROKER_GATEWAY=robinhood_mcp`, the script copies your sign-in
(`~/.quant-agent-trading-platform/robinhood_mcp.json`, from
`python -m trading_platform_api.broker.mcp.login` with the default file store) onto
the volume when it isn't there yet; after signing in again, `-NewSignIn` replaces
it. Robinhood rotates the refresh token on every
use, so don't run Compose and Kubernetes against Robinhood at the same time: the
first to refresh leaves the other with a dead token, and you have to sign in again.
`deploy/k8s/dev.ps1 -Paper` runs the cluster on the paper broker whatever `.env` says.

## Continuous integration

GitHub Actions runs the `ci` workflow on pull requests and pushes to `main`.

| Job | Check |
| --- | --- |
| `format` | Patch whitespace and Ruff formatting for changed Python files |
| `lint` | Ruff correctness, whitespace, and unit size and complexity checks across the backend and its tests |
| `pylint` | Pylint errors across the API package |
| `test` | Offline backend tests with the optional provider packages installed, plus a production dashboard build |
| `types` | TypeScript checks across the dashboard |
| `compose` | Validate Compose and build the API and worker images |

To format an edited Python file before opening a PR, install `ruff==0.17.6` and
run `python -m ruff format --target-version py311 <path-to-file>`.

The size and complexity limits in `ruff.toml` (complexity 10, 4 arguments, 30
statements, 10 branches, 6 returns per function) follow SIG's maintainability
guidelines, and CI enforces them as they are; `python -m ruff check <path>` checks a
file against them. An exception takes an inline `# noqa` with its reason.

## Phase R strategy controls

Open **Strategies** or read `GET /strategies/registry`. On first use, US research
and long momentum inherit the gateway mode with half of equity each. Long
momentum starts on demand. Ranked momentum and its research-reviewed variant
start in monthly shadow mode with zero trading capital. The combined strategy
uses the research model on ranked candidates, which may consume provider tokens.
Switch it off to disable these reviews. The CN market descriptor is inactive.

Use the authenticated `POST /strategies/registry/{strategy_id}/mode` endpoint
with the displayed version and changed fields. Reductions apply immediately.
Approve other changes via `POST /strategies/registry/changes/{change_id}/approve`
with an `approved_by` name. Release budget before allocating it elsewhere.
Use either a fraction of equity or a fixed dollar amount. Promotion needs a
matching proven backtest. Live mode also requires current mandate consent.
Strategy mode does not grant automatic submission.

Existing holdings start in the manual sleeve. After a sync, resolve differences
through `POST /strategies/sleeves/{symbol}` with the current sleeve version and
the complete allocation, for example `{"version":0,"quantities":{"manual":5}}`.
When additional shares join an existing holding, also supply the verified
per-share `acquisition_price` of those shares. Reconcile open orders and stops
first. Verify safety again before resuming.

The market cycle reviews exits before entries and flags opposing proposals.
Cash from an unfilled sale is unavailable. Daily reviews group US orders and
observations by strategy. Veto outcomes use five trading sessions of adjusted
closes and a 10 basis point round-trip estimate. For portfolio validation, use
`POST /backtests/ranked-reviewed` with the same dates, starting cash and costs
as the ranked source. Missing candidate reviews block promotion. The paired
comparison uses held-out daily return differences after simulated costs.
