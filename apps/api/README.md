# Trading API

The FastAPI service handles research requests, order workflows, portfolio
queries, and the dashboard API. It imports its implementation from the
[shared Python package](../../packages/trading-platform/README.md). This app
also houses the Python test suite for the API, worker, and package.

## Run locally

From the repository root, use Python 3.11 or later in a virtual environment.

```sh
python -m pip install -e "./packages/trading-platform[test,providers]"
python -m uvicorn trading_platform_api.main:app --reload
python -m pytest -q apps/api
```

The API defaults to port 8000 and stores state under **apps/data/**. Set
`TRADING_PLATFORM_DB_PATH` to share a different database with the
[worker](../worker/README.md). The [root README](../../README.md) documents
broker configuration, API authentication, and Compose.
