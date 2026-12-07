# Trading API

The FastAPI service handles research requests, order workflows, portfolio
queries, and the dashboard API. It imports its implementation from the
[shared Python package](../trading-platform/README.md). This package
also houses the Python test suite for the API, worker, and package.

## Run locally

From the repository root, use Python 3.11 or later in a virtual environment.

```sh
python -m pip install -e "./packages/trading-platform[test,providers]"
python -m uvicorn trading_platform_api.main:app --reload
python -m pytest -q packages/api
```

The API defaults to port 8000 and stores state under **data/**. Set
`TRADING_PLATFORM_DB_PATH` to share a different database with the
[worker](../../README.md#run-worker). The [root README](../../README.md) documents
broker configuration, API authentication, and Compose.
