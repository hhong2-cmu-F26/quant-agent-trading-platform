# Trading worker

The worker processes durable tasks in the API's SQLite database. With the
scheduler enabled, it also queues research, ingestion, and review jobs on
trading days. Its entry point is `run.py`, which delegates to the
[shared Python package](../../packages/trading-platform/README.md).

## Run locally

From the repository root, use the same Python environment, database, and
broker settings as the [API](../api/README.md).

```sh
python -m pip install -e ./packages/trading-platform
python apps/worker/run.py
```

Use `--schedule` to enable scheduling or `--tick` to queue due jobs from
an external scheduler. Use `--max-iterations 1 --poll-interval 0` for a
one-shot check. The [dry-run drill](../../docs/dry-run-drill.md) documents
the paper trading loop.
