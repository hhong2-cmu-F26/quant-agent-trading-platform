from test_research_service import make_service
from trading_platform_api.research.memory.reporting import (
    render_report,
    write_report_tree,
)
from trading_platform_api.core.sqlite_store import SQLiteStore
from trading_platform_api.core.store import InMemoryStore


def test_report_tree_has_every_section_and_a_complete_report(tmp_path):
    run = make_service(InMemoryStore()).analyze("AAPL", trade_date="2025-01-02")
    complete = write_report_tree(run, tmp_path / "out")
    text = complete.read_text(encoding="utf-8")
    for heading in (
        "I. Analyst Team Reports",
        "II. Research Team Decision",
        "III. Trading Team Plan",
        "IV. Risk Management Team Decision",
        "V. Portfolio Manager Decision",
    ):
        assert heading in text
    assert "rating Overweight" in text and "Sentiment Analyst" in text
    assert sorted(p.name for p in (tmp_path / "out" / "1_analysts").iterdir()) == [
        "fundamentals.md",
        "market.md",
        "news.md",
        "sentiment.md",
    ]
    assert render_report(run) == text


def test_cli_analyze_report_and_runs(tmp_path, monkeypatch, capsys):
    from trading_platform_api import cli

    db = tmp_path / "cli.db"
    monkeypatch.setenv("TRADING_PLATFORM_DB_PATH", str(db))
    store = SQLiteStore(db)
    monkeypatch.setattr(cli, "_store", lambda: store)
    monkeypatch.setattr(cli, "_service", lambda s: make_service(s))

    assert (
        cli.main(["analyze", "aapl", "--date", "2025-01-02", "--analysts", "market"])
        == 0
    )
    assert "# Trading Analysis Report: AAPL" in capsys.readouterr().out
    run_id = store.list_research_runs()[0].id
    assert cli.main(["runs"]) == 0 and run_id in capsys.readouterr().out
    assert cli.main(["report", run_id, "--out", str(tmp_path / "r")]) == 0
    assert (tmp_path / "r").exists()
    assert cli.main(["report", "research_missing"]) == 1
