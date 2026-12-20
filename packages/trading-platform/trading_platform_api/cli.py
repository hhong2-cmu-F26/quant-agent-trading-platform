"""Command line for research runs.

    python -m trading_platform_api.cli analyze AAPL [--date 2025-01-02] [--analysts market,news] [--out DIR]
    python -m trading_platform_api.cli backtest AAPL MSFT --start 2025-01-01 --end 2025-03-31 [--every 5]
    python -m trading_platform_api.cli report RUN_ID [--out DIR]
    python -m trading_platform_api.cli runs [--symbol AAPL]

Runs read the same environment as the API and worker (database, LLM provider and
vendors) and are stored like any other research run. Nothing here proposes or
submits orders.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .research.memory.reporting import render_report, write_report_tree


def _store():
    from .core.sqlite_store import SQLiteStore
    from .ops.worker_service import default_db_path

    return SQLiteStore(os.getenv("TRADING_PLATFORM_DB_PATH", str(default_db_path())))


def _service(store):
    from .data.ingestion import BarIngestionService
    from .research.service import ResearchService, ResearchSetup

    return ResearchService(store, ResearchSetup(ingestion=BarIngestionService(store)))


def _emit(run, out: str | None) -> None:
    if out:
        path = write_report_tree(
            run, Path(out) / f"{run.symbol}_{run.trade_date}_{run.id}"
        )
        print(f"report written to {path}")
    else:
        print(render_report(run))


def _analysts(raw: str | None) -> list[str] | None:
    return [a.strip() for a in raw.split(",") if a.strip()] if raw else None


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m trading_platform_api.cli", description=__doc__.split("\n\n")[0]
    )
    sub = parser.add_subparsers(dest="command", required=True)

    halt = sub.add_parser("halt", help="stop ordinary broker submissions")
    halt.add_argument("--reason", required=True, type=str.strip)
    halt.add_argument("--broker-only", action="store_true")

    analyze = sub.add_parser("analyze", help="run the research graph for one symbol")
    analyze.add_argument("symbol")
    analyze.add_argument(
        "--date", help="trade date YYYY-MM-DD (default: today in New York)"
    )
    analyze.add_argument(
        "--analysts", help="comma-separated: market,social,news,fundamentals"
    )
    analyze.add_argument(
        "--out", help="write a report tree under this directory instead of printing"
    )

    backtest = sub.add_parser(
        "backtest", help="replay research over a date grid and score it"
    )
    backtest.add_argument("symbols", nargs="+")
    backtest.add_argument("--start", required=True)
    backtest.add_argument("--end", required=True)
    backtest.add_argument(
        "--every", type=int, default=5, help="days between analysis dates"
    )
    backtest.add_argument("--analysts")

    report = sub.add_parser("report", help="print or write a stored run's report")
    report.add_argument("run_id")
    report.add_argument("--out")

    runs = sub.add_parser("runs", help="list recent research runs")
    runs.add_argument("--symbol")
    runs.add_argument("--limit", type=int, default=20)
    return parser


def _analyze(store, args) -> int:
    from .research.service import RunOptions

    run = _service(store).analyze(
        args.symbol,
        args.date,
        RunOptions(analysts=_analysts(args.analysts), agent_id="cli"),
    )
    _emit(run, args.out)
    return 0


def _backtest(store, args) -> int:
    from .research.evals.backtest import (
        BacktestGrid,
        backtest_summary,
        run_research_backtest,
    )

    record = run_research_backtest(
        _service(store),
        BacktestGrid(
            args.symbols,
            args.start,
            args.end,
            every_n_days=args.every,
            analysts=_analysts(args.analysts),
        ),
    )
    print(json.dumps(backtest_summary(record), indent=2, default=str))
    return 0


def _report(store, args) -> int:
    run = store.get_research_run(args.run_id)
    if run is None:
        print(f"no research run {args.run_id}", file=sys.stderr)
        return 1
    _emit(run, args.out)
    return 0


def _runs(store, args) -> int:
    for run in store.list_research_runs(symbol=args.symbol, limit=args.limit):
        print(
            f"{run.id}  {run.symbol:6} {run.trade_date}  {run.status.value:9} {run.rating or '-'}"
        )
    return 0


def _halt(store, args):
    import getpass
    from .broker.halt import HaltGuard

    if not args.reason:
        raise ValueError("reason required")
    print(
        HaltGuard(store).halt("cli:" + getpass.getuser(), args.reason, args.broker_only)
    )
    return 0


_COMMANDS = {
    "halt": _halt,
    "analyze": _analyze,
    "backtest": _backtest,
    "report": _report,
    "runs": _runs,
}


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    return _COMMANDS[args.command](_store(), args)


if __name__ == "__main__":
    sys.exit(main())
