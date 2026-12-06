# Trading platform Python package

The `quant-agent-trading-platform` distribution provides the
`trading_platform_api` import package for the [API](../../apps/api/README.md)
and [worker](../../apps/worker/README.md). It contains the order and risk
rules, broker adapters, research graph, market data, task processing, and
persistence.

## Install and test

From the repository root, use Python 3.11 or later.

```sh
python -m pip install -e "./packages/trading-platform[test,providers]"
python -m pytest -q apps/api
```

The base installation includes the Anthropic and scripted clients. The
`providers` extra adds OpenAI-compatible, Google, and Bedrock clients.
The `keyring` extra enables the optional OS-backed OAuth secret store.

Editable installs keep the shared database and cache under **apps/data/**.
A regular installation outside the checkout uses **data/** in the working
directory. `TRADING_PLATFORM_DB_PATH` and
`TRADING_PLATFORM_DATA_CACHE_DIR` override those paths independently.
