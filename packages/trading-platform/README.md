# Trading platform Python package

The `quant-agent-trading-platform` distribution provides the
`trading_platform_api` import package. It contains the order and risk rules,
broker adapters, research graph, market data, task processing, and persistence,
and the two services that run them:

- the API, a FastAPI app (`trading_platform_api.main:app`) for research requests,
  order workflows, portfolio queries and the dashboard;
- the worker (`python -m trading_platform_api.ops.worker_service`), which runs
  durable tasks and the trading-day scheduler; see [Run Worker](../../README.md#run-worker).

`tests/` holds the Python test suite, and `Dockerfile` builds both services'
images (targets `api` and `worker`).

## Install, test and run

From the repository root, use Python 3.11 or later.

```sh
python -m pip install -e "./packages/trading-platform[test,providers]"
python -m pytest -q packages/trading-platform
python -m uvicorn trading_platform_api.main:app --reload
```

The API defaults to port 8000. The [root README](../../README.md) documents broker
configuration, API authentication, and Compose.

The base installation includes the Anthropic and scripted clients. The
`providers` extra adds OpenAI-compatible, Google, and Bedrock clients.
The `keyring` extra enables the optional OS-backed OAuth secret store.

Editable installs keep the shared database and cache under **data/** at the
repository root. A regular installation outside the checkout uses **data/** in the
working directory. `TRADING_PLATFORM_DB_PATH` and
`TRADING_PLATFORM_DATA_CACHE_DIR` override those paths independently.

## Layout

Each folder of `trading_platform_api` is one part of the platform. Imports mostly
run one way: `core` imports nothing else; `data` and `broker` build on `core`;
`trading` and `strategies` build on those; `research`, `assistants` and `ops` sit on
top, and `main.py` (the API) and `cli.py` use all of them. A few imports cross that
order on purpose:

- `data/router.py` asks `broker/factory.py` whether broker credentials exist, to
  choose a quote source.
- `strategies/parameter_governance.py` checks research parameters and their golden
  eval before approving them, and `strategies/scoring.py` names the research
  strategy's id.
- `broker/mcp/reply_check.py` reads the worker's database path, inside its command.

| Folder | What it holds |
|---|---|
| `core/` | The models and price bars, the in-memory and SQLite stores, data paths, the API token guard |
| `data/` | Market data: ingestion, vendors, documents, the market calendar |
| `broker/` | The broker gateways, the paper broker, oversight, realized results |
| `broker/mcp/` | The broker's MCP transport: client, sign-in, checks against real replies |
| `trading/` | From proposal to order: risk, protection, protective exits, the execution policy, live safety, reconciliation, broker order sync, portfolio sync |
| `strategies/` | The momentum strategy, its backtest, paper trading, score cards, parameter governance |
| `research/` | The LLM research layer: `service.py`, `parameters.py` and `planner.py`, plus the folders below |
| `research/graph/` | The graph, its state, the agents, their shared context, schemas and rating parsing |
| `research/llm/` | Chat model construction, provider clients, the scripted model, the token budget |
| `research/tools/` | What the agents read: market and research tools, evidence, the entity graph, post screening, portfolio context |
| `research/memory/` | Decision memory and reports |
| `research/evals/` | Golden cases, replays, evaluation and research backtests |
| `research/credit/` | Agent credit: the ledger, analyst leans, records in prompts, tiers |
| `research/bridge/` | The bridge from a decision to an order proposal |
| `assistants/` | Read-only agents for people: the desk and incident triage |
| `ops/` | Running the platform: the worker and its service, the scheduler, the trading cycle, the daily review, the drill, live model checks |

Commands run as modules, for example `python -m trading_platform_api.ops.worker_service`
or `python -m trading_platform_api.broker.mcp.login`.
