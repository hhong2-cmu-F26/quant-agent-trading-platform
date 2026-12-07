import pytest

from trading_platform_api.data.errors import (
    NoMarketDataError,
    VendorNotConfiguredError,
    VendorUnavailableError,
)
from trading_platform_api.data.fallback import first_available
from trading_platform_api.research.tools.research_tools import (
    DataSources,
    build_fundamentals_tools,
)


def raise_(exc):
    def call():
        raise exc

    return call


def test_first_vendor_that_serves_wins_in_configured_order(monkeypatch):
    sources = {
        "a": raise_(NoMarketDataError("X")),
        "b": lambda: "from b",
        "c": lambda: "from c",
    }
    assert first_available("statement", sources, order=("a", "b", "c")) == "from b"
    monkeypatch.setenv("TRADING_PLATFORM_STATEMENT_VENDORS", "c,b")
    assert first_available("statement", sources) == "from c"


def test_unavailable_outranks_no_data_and_untyped_errors_do_not_end_the_run():
    with pytest.raises(VendorUnavailableError, match="b: RuntimeError"):
        first_available(
            "statement",
            {"a": raise_(NoMarketDataError("X")), "b": raise_(RuntimeError("boom"))},
            order=("a", "b"),
        )
    with pytest.raises(NoMarketDataError):
        first_available(
            "statement",
            {
                "a": raise_(NoMarketDataError("X")),
                "b": raise_(VendorNotConfiguredError("no key")),
            },
            order=("a", "b"),
        )
    with pytest.raises(VendorNotConfiguredError):
        first_available("statement", {"a": lambda: "x"}, order=("z",))


def test_statement_tool_prefers_sec_edgar_and_falls_back_to_yahoo():
    class Sec:
        @staticmethod
        def get_balance_sheet(ticker, freq, as_of):
            raise NoMarketDataError(ticker, ticker, "not a US SEC filer")

    class Yahoo:
        def statement(self, ticker, kind, freq, as_of):
            return f"yahoo {kind} {as_of}"

    sources = DataSources(yahoo=Yahoo(), sec_edgar=Sec())
    balance = build_fundamentals_tools(sources.yahoo, sources)[1]
    out = balance.func(
        freq="annual", curr_date="2024-03-01", ticker="SHOP.TO", trade_date="2024-03-01"
    )
    assert out == "yahoo balance_sheet 2024-03-01"


def test_disabled_vendors_are_left_out(monkeypatch):
    assert (
        DataSources.from_env().sec_edgar is None
    )  # conftest disables external vendors
    monkeypatch.setenv("TRADING_PLATFORM_DISABLED_VENDORS", "")
    assert DataSources.from_env().sec_edgar is not None


def test_news_tools_offer_macro_and_prediction_markets_only_when_enabled(monkeypatch):
    from trading_platform_api.research.tools.research_tools import build_news_tools

    class Fred:
        @staticmethod
        def get_macro_data(indicator, as_of_date, look_back_days):
            return f"{indicator} to {as_of_date}"

    yahoo = object()
    assert [t.name for t in build_news_tools(yahoo, DataSources(yahoo=yahoo))] == [
        "get_news",
        "get_global_news",
    ]
    tools = {
        t.name: t
        for t in build_news_tools(
            yahoo, DataSources(yahoo=yahoo, fred=Fred(), polymarket=object())
        )
    }
    assert set(tools) == {
        "get_news",
        "get_global_news",
        "get_macro_indicators",
        "get_prediction_markets",
    }
    # the model cannot ask past the run's date
    assert (
        tools["get_macro_indicators"].func("cpi", "2030-01-01", trade_date="2024-05-01")
        == "cpi to 2024-05-01"
    )

    monkeypatch.setenv("TRADING_PLATFORM_DISABLED_VENDORS", "")
    monkeypatch.delenv("FRED_API_KEY", raising=False)
    sources = DataSources.from_env()
    assert sources.fred is None and sources.polymarket is not None
    monkeypatch.setenv("FRED_API_KEY", "k")
    assert DataSources.from_env().fred is not None


def test_news_prompt_names_only_offered_tools():
    from langchain_core.messages import HumanMessage

    from test_research_graph import scripted_pair
    from trading_platform_api.research.graph.agents.news_analyst import (
        create_news_analyst,
    )
    from trading_platform_api.research.tools.research_tools import build_news_tools

    llms = scripted_pair()
    yahoo = object()
    node = create_news_analyst(
        llms.quick, build_news_tools(yahoo, DataSources(yahoo=yahoo))
    )
    node(
        {
            "trade_date": "2025-01-02",
            "company_of_interest": "AAPL",
            "messages": [HumanMessage("AAPL")],
        }
    )
    prompt = llms.quick.calls[-1]["prompt"]
    assert (
        "get_global_news(curr_date" in prompt and "get_macro_indicators" not in prompt
    )


def test_sentiment_feeds_mark_switched_off_or_failing_sources():
    from trading_platform_api.research.tools.research_tools import SentimentFeeds

    class Yahoo:
        def news(self, t, s, e):
            return f"news {t}"

    class BrokenReddit:
        @staticmethod
        def fetch_reddit_posts(*a, **k):
            raise RuntimeError("feed moved")

    news, stocktwits, reddit = SentimentFeeds(
        DataSources(yahoo=Yahoo(), reddit=BrokenReddit())
    ).collect("AAPL", "2025-01-01", "2025-01-08")
    assert news == "news AAPL"
    assert "switched off" in stocktwits and "feed moved" in reddit
