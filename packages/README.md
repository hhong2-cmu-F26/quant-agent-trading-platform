# Packages

Every package of the platform is in this folder; the API and the worker both run
from the trading-platform package. Each package has its own README covering what
it does and how to run, test and build it.

| Package | Language | What it is |
| --- | --- | --- |
| [trading-platform](trading-platform/README.md) | Python | Order and risk rules, broker adapters, research graph, market data, task processing and persistence, and the FastAPI service and worker that run them, with the Python tests and the services' Dockerfile. Installed as `quant-agent-trading-platform`, imported as `trading_platform_api`. |
| [web](web/README.md) | TypeScript | The Next.js operator dashboard. |

How they depend on each other:

```text
web ──HTTP──> api ─────────┐
                           ├── trading-platform ── one SQLite database
              worker ──────┘
```

The API (`uvicorn trading_platform_api.main:app`) and the worker
(`python -m trading_platform_api.ops.worker_service`, see
[Run Worker](../README.md#run-worker)) are two processes over the same package and
database.

Commands in each README run from the repository root. Runtime state (the SQLite
database and vendor caches) goes to `data/` at the root, which git ignores.
