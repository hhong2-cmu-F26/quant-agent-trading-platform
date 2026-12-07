import pytest

from test_research_graph import scripted_pair
from test_research_service import make_service
from trading_platform_api.research.service import RunOptions
from trading_platform_api.research.graph import checkpointer
from trading_platform_api.core.store import InMemoryStore


def flaky_pair():
    """Fails once when the first risk debater speaks (after analysts, debate and trader), then behaves."""
    llms = scripted_pair()
    inner = llms.quick.responder
    state = {"failed": False}

    def responder(messages, tools):
        if (
            not tools
            and "Aggressive Risk Analyst" in " ".join(str(m.content) for m in messages)
            and not state["failed"]
        ):
            state["failed"] = True
            raise RuntimeError("provider hiccup")
        return inner(messages, tools)

    object.__setattr__(llms.quick, "responder", responder)
    return llms


def test_a_failed_run_resumes_from_its_checkpoint_and_then_clears_it(tmp_path):
    store = InMemoryStore()
    llms = flaky_pair()
    service = make_service(store, llms=llms, checkpoint_dir=tmp_path)
    with pytest.raises(RuntimeError, match="hiccup"):
        service.analyze("AAPL", "2025-01-02", RunOptions(analysts=["market"]))
    analyst_calls = sum(1 for c in llms.quick.calls if c.get("tools"))

    run = service.analyze("AAPL", "2025-01-02", RunOptions(analysts=["market"]))
    assert run.status == "completed" and run.rating == "Overweight"
    assert run.resumed_from_step is not None
    assert (
        sum(1 for c in llms.quick.calls if c.get("tools")) == analyst_calls
    )  # analysts were not rerun
    assert [e["event_type"] for e in store.list_audit_events()][-3:] == [
        "research_run_resumed",
        "research_evidence_checked",
        "research_run_completed",
    ]

    fresh = service.analyze("AAPL", "2025-01-02", RunOptions(analysts=["market"]))
    assert fresh.resumed_from_step is None  # the completed run cleared its checkpoint


def test_changed_settings_do_not_resume_another_graph(tmp_path):
    store = InMemoryStore()
    service = make_service(store, llms=flaky_pair(), checkpoint_dir=tmp_path)
    with pytest.raises(RuntimeError):
        service.analyze("AAPL", "2025-01-02", RunOptions(analysts=["market"]))
    run = service.analyze("AAPL", "2025-01-02", RunOptions(analysts=["market", "news"]))
    assert run.resumed_from_step is None


def test_checkpoint_paths_cannot_escape_their_directory(tmp_path):
    with pytest.raises(ValueError):
        checkpointer._db_path(tmp_path, "../../etc/passwd")
