import pytest

from trading_platform_api.data.errors import NoMarketDataError, VendorNotConfiguredError, VendorUnavailableError
from trading_platform_api.data.fallback import first_available
from trading_platform_api.research.research_tools import DataSources, build_fundamentals_tools


def raise_(exc):
    def call():
        raise exc
    return call


def test_first_vendor_that_serves_wins_in_configured_order(monkeypatch):
    sources = {"a": raise_(NoMarketDataError("X")), "b": lambda: "from b", "c": lambda: "from c"}
    assert first_available("statement", sources, order=("a", "b", "c")) == "from b"
    monkeypatch.setenv("TRADING_PLATFORM_STATEMENT_VENDORS", "c,b")
    assert first_available("statement", sources) == "from c"


def test_unavailable_outranks_no_data_and_untyped_errors_do_not_end_the_run():
    with pytest.raises(VendorUnavailableError, match="b: RuntimeError"):
        first_available("statement", {"a": raise_(NoMarketDataError("X")), "b": raise_(RuntimeError("boom"))},
                        order=("a", "b"))
    with pytest.raises(NoMarketDataError):
        first_available("statement", {"a": raise_(NoMarketDataError("X")),
                                      "b": raise_(VendorNotConfiguredError("no key"))}, order=("a", "b"))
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
    out = balance.func(freq="annual", curr_date="2024-03-01", ticker="SHOP.TO", trade_date="2024-03-01")
    assert out == "yahoo balance_sheet 2024-03-01"


def test_disabled_vendors_are_left_out(monkeypatch):
    assert DataSources.from_env().sec_edgar is None  # conftest disables external vendors
    monkeypatch.setenv("TRADING_PLATFORM_DISABLED_VENDORS", "")
    assert DataSources.from_env().sec_edgar is not None
