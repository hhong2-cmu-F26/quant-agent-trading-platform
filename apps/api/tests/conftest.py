import pytest


@pytest.fixture(autouse=True)
def offline_vendors(monkeypatch):
    """Unit tests never reach the external research vendors; integration tests opt back in."""
    monkeypatch.setenv("TRADING_PLATFORM_DISABLED_VENDORS",
                       "sec_edgar,alpha_vantage,fred,polymarket,reddit,stocktwits")
