# Packages

Every service and library in the platform is a package in this folder. Each one
has its own README covering what it does and how to run, test and build it.

| Package | Language | What it is |
| --- | --- | --- |
| [trading-platform](trading-platform/README.md) | Python | The shared library: order and risk rules, broker adapters, research graph, market data, task processing and persistence. Installed as `quant-agent-trading-platform`, imported as `trading_platform_api`. |
| [api](api/README.md) | Python | The FastAPI service, its Dockerfile, and the Python test suite for every Python package. |
| [worker](worker/README.md) | Python | The entry point for durable tasks and the trading-day scheduler. |
| [web](web/README.md) | TypeScript | The Next.js operator dashboard. |

How they depend on each other:

```text
web ──HTTP──> api ──imports──> trading-platform <──imports── worker
                    \                                     /
                     └──────── one SQLite database ──────┘
```

Commands in each README run from the repository root. Runtime state (the SQLite
database and vendor caches) goes to `data/` at the root, which git ignores.
