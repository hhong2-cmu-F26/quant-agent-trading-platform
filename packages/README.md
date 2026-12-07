# Packages

Every package of the platform is in this folder; the worker runs from the
trading-platform package. Each package has its own README covering what it does
and how to run, test and build it.

| Package | Language | What it is |
| --- | --- | --- |
| [trading-platform](trading-platform/README.md) | Python | The shared library: order and risk rules, broker adapters, research graph, market data, task processing and persistence. Installed as `quant-agent-trading-platform`, imported as `trading_platform_api`. |
| [api](api/README.md) | Python | The FastAPI service, its Dockerfile, and the Python test suite for every Python package. |
| [web](web/README.md) | TypeScript | The Next.js operator dashboard. |

How they depend on each other:

```text
web ──HTTP──> api ──imports──> trading-platform <──runs── worker
                    \                                  /
                     └────── one SQLite database ─────┘
```

The worker has no package of its own: it is the shared package run as
`python -m trading_platform_api.ops.worker_service` (see
[Run Worker](../README.md#run-worker)).

Commands in each README run from the repository root. Runtime state (the SQLite
database and vendor caches) goes to `data/` at the root, which git ignores.
