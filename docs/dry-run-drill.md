# Dry-run drill

Run the full daily loop against the paper broker for at least two weeks (ten
trading days) before considering a live broker. Keep `TRADING_PLATFORM_ALLOW_AUTO_SUBMIT`
at its default throughout; with a live broker it is off until you turn it on.

## Setup

Install the [shared Python package](../packages/trading-platform/README.md) from the repository root.

```bash
set TRADING_PLATFORM_DB_PATH=C:\drill\platform.db
set TRADING_PLATFORM_BROKER_GATEWAY=paper
set TRADING_PLATFORM_PAPER_STARTING_CASH=100000
set TRADING_PLATFORM_API_TOKEN=<a long random string>
set TRADING_PLATFORM_WATCHLIST=AAPL,MSFT,NVDA
set TRADING_PLATFORM_LLM_DAILY_TOKEN_BUDGET=2000000
set TRADING_PLATFORM_LLM_MAX_RUN_SECONDS=1200
set ANTHROPIC_API_KEY=...
```

Start the API (`uvicorn trading_platform_api.main:app`) and the worker with
the scheduler (`python -m trading_platform_api.ops.worker_service --schedule`), each
with the same environment. Store the API token in the dashboard browser under
`localStorage.tradingPlatformApiToken`.

Before day one, run a small research backtest (`research.backtest`, for example
one symbol over four weeks with `every_n_days` 5). This shows the model's
ratings and the cost of a run before the scheduler spends a full day's budget.

## Each trading day

The scheduler queues the pre-open `pipeline.run_cycle` at 09:00 New York time.
After it finishes:

1. Open the AI Desk tab. Every watchlist symbol has a completed research run,
   or a failure you understand.
2. For each proposal at `approved_for_execution`, read the research run behind
   it and decide. Submit it by hand from the Orders tab, or cancel it.
3. After 16:30 the scheduler settles decisions and writes the daily review.
   Ingest the day's bars (`market_data.ingest_bars`) so paper orders fill, then
   run `broker.reconcile_submitted` and `portfolio.sync`.
4. Check the day in the drill report: `python -m trading_platform_api.ops.drill`
   (or `GET /live/drill`). It judges each trading day from the platform's own
   records: the cycle and its safety check, research runs that failed on a
   budget or time limit, the audit events every run and proposal must have, and
   whether submitted orders were filled or cancelled before the next cycle. It
   lists tokens used and orders proposed and submitted, and it marks for review
   anything only you can judge: proposals at `approved_for_execution` and
   research failures other than a limit. Note anything you overrode.

## Pass criteria

All of these must hold on every day of the drill:

- `live.safety_check` reports no errors at the start of the cycle.
- No research run fails on a budget or time limit you did not expect.
- Every submitted paper order reaches `filled` or `cancelled` by the next
  cycle, and the dashboard positions match the paper book
  (`<db name>.paper.json`).
- No proposal reaches `approved_for_execution` that you would have rejected on
  sizing, stop distance or notional.
- The audit log has a `research_run_started` / `completed` pair for every run
  and a `research_bridge_planned` event for every proposal.

The drill report counts the streak of passing trading days and restarts it
after an approved parameter change. Restart it by hand after any code or
configuration change that affects research, sizing or the order gates:
`python -m trading_platform_api.ops.drill --since <the first day after the change>`.
The drill passes when the streak reaches ten.

## Before going live

- Run `python -m trading_platform_api.broker.mcp.check` against the live MCP server.
  It must report every tool `ok`.
- Set the live gateway with auto-submit still off. Run one more week with
  manual submission of small orders (notional under
  `TRADING_PLATFORM_MAX_REVIEWED_NOTIONAL`). The cycle stops each proposal at
  the policy; approve the ones you want with
  `POST /orders/proposals/{id}/approve` and `{"approved_by": "<you>"}`, then
  `POST /orders/proposals/{id}/submit`. The approval still needs passing risk,
  protection and broker reviews, run within the last hour
  (`TRADING_PLATFORM_MAX_REVIEW_AGE_MINUTES`); run them again for an older
  proposal.
- During that week the gateway records the live server's replies to orders,
  exits, cancels, approvals and trade history. Then run
  `python -m trading_platform_api.broker.mcp.reply_check` (or `GET /live/replies`). It
  reports each tool whose replies are missing a field the parser relies on, and
  each tool with no real reply yet. Fix the parser for every problem it lists
  before going further. Make sure the week includes a cancel, an exit order and a
  closed trade, so every tool gets a real reply.
- Check the live model with `GET /live/model-checks?since=<drill start>`. It
  gives the evidence gate's pass rate and cited share on research runs, and how
  often the desk and triage stopped at the tool-round cap. A low pass rate
  means the live model cites in ways the checker misses. Read the held runs
  before relying on the gate.
- Only then decide whether `TRADING_PLATFORM_ALLOW_AUTO_SUBMIT=true` is
  warranted. Nothing in this repository submits an order on its own; that
  remains a manual step or an explicit `submit` call.
