"""News and fundamentals tools for the News and Fundamentals Analysts.

Every dated tool reads ``trade_date`` from graph state and never serves data
past it. A vendor failure is returned to the model as an explicit
"unavailable" message: an exception out of a tool would end the run, and an
empty string would read as "nothing happened".
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Annotated, Any

from langchain_core.tools import tool
from langgraph.prebuilt import InjectedState

from ...data.date_window import DateRange, as_of, is_historical, serve_window
from ...data.documents import stored_fundamentals, stored_news
from ...data.errors import NoMarketDataError, VendorError
from ...data.fallback import first_available
from ...data.vendors.yahoo_research import YahooResearchVendor
from ...core.store import Repository

EXTERNAL_VENDORS = (
    "sec_edgar",
    "alpha_vantage",
    "fred",
    "polymarket",
    "reddit",
    "stocktwits",
    "robinhood",
)


@dataclass
class DataSources:
    """The research data vendors a run may use. ``None`` means that vendor is off.

    ``from_env`` turns on every vendor that needs no key, plus those whose key is set,
    minus any named in ``TRADING_PLATFORM_DISABLED_VENDORS``.
    """

    yahoo: YahooResearchVendor = field(default_factory=YahooResearchVendor)
    sec_edgar: Any | None = None
    fred: Any | None = None
    polymarket: Any | None = None
    alpha_vantage: Any | None = None
    stocktwits: Any | None = None
    reddit: Any | None = None
    robinhood: Any | None = None
    screen_factory: Callable[[str], Any] | None = None

    @classmethod
    def from_env(cls, yahoo: YahooResearchVendor | None = None) -> "DataSources":
        disabled = {
            v.strip().lower()
            for v in os.getenv("TRADING_PLATFORM_DISABLED_VENDORS", "").split(",")
        }
        sources = cls(yahoo=yahoo or YahooResearchVendor())
        if "sec_edgar" not in disabled:
            from ...data.vendors import sec_edgar

            sources.sec_edgar = sec_edgar
        if "fred" not in disabled and os.getenv("FRED_API_KEY"):
            from ...data.vendors import fred

            sources.fred = fred
        if "alpha_vantage" not in disabled and os.getenv("ALPHA_VANTAGE_API_KEY"):
            from ...data.vendors import alpha_vantage

            sources.alpha_vantage = alpha_vantage
        if "stocktwits" not in disabled:
            from ...data.vendors import stocktwits

            sources.stocktwits = stocktwits
        if "reddit" not in disabled:
            from ...data.vendors import reddit

            sources.reddit = reddit
        if os.getenv("TYPESAFE_API_KEY"):
            from .post_screen import jev_screen

            sources.screen_factory = jev_screen
        if "polymarket" not in disabled:
            from ...data.vendors import polymarket

            sources.polymarket = polymarket
        if "robinhood" not in disabled:
            from ...broker.factory import robinhood_credentials_available

            if robinhood_credentials_available():
                from ...data.vendors.robinhood import RobinhoodResearchVendor

                sources.robinhood = RobinhoodResearchVendor.from_env()
        return sources

    def statement_sources(
        self, ticker: str, kind: str, freq: str, as_of_date: str | None
    ) -> dict[str, Callable[[], str]]:
        sources: dict[str, Callable[[], str]] = {
            "yfinance": lambda: self.yahoo.statement(ticker, kind, freq, as_of_date)
        }
        if self.sec_edgar is not None:
            sources["sec_edgar"] = lambda: getattr(self.sec_edgar, f"get_{kind}")(
                ticker, freq, as_of_date
            )
        if self.alpha_vantage is not None:
            sources["alpha_vantage"] = lambda: getattr(
                self.alpha_vantage, f"get_{kind}"
            )(ticker, freq, as_of_date)
        return sources

    def news_order(self, kind: str, end_date: str | None) -> tuple[str, ...] | None:
        """Yahoo serves only recent articles; a past window reads Alpha Vantage's archive first."""
        if (
            os.getenv(f"TRADING_PLATFORM_{kind.upper()}_VENDORS")
            or self.alpha_vantage is None
        ):
            return None
        return ("alpha_vantage", "yfinance") if is_historical(end_date) else None

    def call(
        self,
        kind: str,
        fetchers: dict[str, Callable[[], str]],
        order: tuple[str, ...] | None = None,
    ) -> str:
        """The first answer among ``fetchers`` (keyed by vendor), skipping vendors that are off.
        Yahoo is always on."""
        configured = {
            "yfinance": True,
            "alpha_vantage": self.alpha_vantage is not None,
            "robinhood": self.robinhood is not None,
        }
        sources = {name: f for name, f in fetchers.items() if configured[name]}
        return first_available(kind, sources, order)


def guarded(name: str, call: Callable[[], str]) -> str:
    try:
        return call()
    except NoMarketDataError as exc:
        return f"<{name}: no data available ({exc}); this is an absence of data, not a neutral finding>"
    except VendorError as exc:
        return f"<{name}: data vendor unavailable ({exc}); do not infer anything from its absence>"


def _news(
    store: Repository | None, sources: DataSources, ticker: str, window: tuple
) -> str:
    """Stored articles for ``ticker`` in ``window`` first, else the news vendors."""
    start, end = window
    stored = stored_news(store, ticker, start, end) if store is not None else None
    if stored:
        return stored
    return guarded(
        "get_news",
        lambda: sources.call(
            "news",
            {
                "yfinance": lambda: sources.yahoo.news(ticker, start, end),
                "alpha_vantage": lambda: sources.alpha_vantage.get_news(
                    ticker, start, end
                ),
            },
            sources.news_order("news", end),
        ),
    )


def build_news_tools(
    vendor: YahooResearchVendor,
    sources: DataSources | None = None,
    store: Repository | None = None,
) -> tuple:
    """News tools. With a ``store``, articles ingested earlier are served first."""
    sources = sources or DataSources(yahoo=vendor)

    @tool
    def get_news(
        start_date: Annotated[str, "Start date in yyyy-mm-dd format"],
        end_date: Annotated[str, "End date in yyyy-mm-dd format"],
        ticker: Annotated[str, InjectedState("company_of_interest")] = "",
        trade_date: Annotated[str, InjectedState("trade_date")] = "",
    ) -> str:
        """Retrieve recent news articles about the instrument under analysis."""
        return serve_window(
            "get_news",
            (start_date, end_date),
            trade_date,
            lambda start, end: _news(store, sources, ticker, (start, end)),
        )

    @tool
    def get_global_news(
        curr_date: Annotated[str, "Current date in yyyy-mm-dd format"],
        look_back_days: Annotated[
            int | None, "Days to look back; omit for the default"
        ] = None,
        limit: Annotated[int | None, "Max articles; omit for the default"] = None,
        trade_date: Annotated[str, InjectedState("trade_date")] = "",
    ) -> str:
        """Retrieve global macroeconomic and market news."""
        date = as_of(curr_date, trade_date) or trade_date
        return guarded(
            "get_global_news",
            lambda: sources.call(
                "global_news",
                {
                    "yfinance": lambda: sources.yahoo.global_news(
                        date, look_back_days, limit
                    ),
                    "alpha_vantage": lambda: sources.alpha_vantage.get_global_news(
                        date, look_back_days, limit
                    ),
                },
                sources.news_order("global_news", date),
            ),
        )

    @tool
    def get_macro_indicators(
        indicator: Annotated[
            str,
            "Macro indicator: a friendly alias such as 'cpi', 'core_pce', 'unemployment', "
            "'fed_funds_rate', '10y_treasury', 'yield_curve', 'real_gdp', 'vix', or a raw "
            "FRED series ID such as 'CPIAUCSL'.",
        ],
        curr_date: Annotated[
            str, "Current date in yyyy-mm-dd format; the end of the window"
        ],
        look_back_days: Annotated[
            int | None, "Trailing window length in days; omit for a 1-year window"
        ] = None,
        trade_date: Annotated[str, InjectedState("trade_date")] = "",
    ) -> str:
        """Retrieve a macroeconomic time series from FRED (policy rates, Treasury yields, inflation, labor,
        growth): title, units, frequency, latest value, change over the window and recent observations."""
        date = as_of(curr_date, trade_date) or trade_date
        return guarded(
            "get_macro_indicators",
            lambda: sources.fred.get_macro_data(indicator, date, look_back_days),
        )

    @tool
    def get_prediction_markets(
        topic: Annotated[
            str,
            "Event topic/keyword, e.g. 'Fed rate cut', 'recession 2026', 'US election', "
            "or a sector/company event.",
        ],
        limit: Annotated[
            int | None, "Max markets to return; omit for a default of 6"
        ] = None,
        trade_date: Annotated[str, InjectedState("trade_date")] = "",
    ) -> str:
        """Retrieve live, market-implied probabilities for forward-looking events from Polymarket: the most-traded
        open markets matching the topic with implied probability, volume, resolution date and recent move."""
        return guarded(
            "get_prediction_markets",
            lambda: sources.polymarket.get_prediction_markets(
                topic, limit, trade_date or None
            ),
        )

    @tool
    def get_politician_trades(
        curr_date: Annotated[
            str,
            "Current date in yyyy-mm-dd format; only trades disclosed by then are shown",
        ],
        ticker: Annotated[str, InjectedState("company_of_interest")] = "",
        trade_date: Annotated[str, InjectedState("trade_date")] = "",
    ) -> str:
        """Retrieve US politicians' disclosed trades in the instrument under analysis (STOCK Act filings via
        Tip Ranks): trade and disclosure dates, politician, party, buy/sell and amount range."""
        date = as_of(curr_date, trade_date) or trade_date
        return guarded(
            "get_politician_trades",
            lambda: sources.robinhood.politician_trades(ticker, date or None),
        )

    tools = [get_news, get_global_news]
    if sources.robinhood is not None:
        tools.append(get_politician_trades)
    if sources.fred is not None:
        tools.append(get_macro_indicators)
    if sources.polymarket is not None:
        tools.append(get_prediction_markets)
    return tuple(tools)


def build_fundamentals_tools(
    vendor: YahooResearchVendor,
    sources: DataSources | None = None,
    store: Repository | None = None,
) -> tuple:
    """Fundamentals tools. With a ``store``, a past date reads the snapshot ingested by then."""
    sources = sources or DataSources(yahoo=vendor)

    @tool
    def get_fundamentals(
        curr_date: Annotated[str, "Current date you are trading at, yyyy-mm-dd"],
        ticker: Annotated[str, InjectedState("company_of_interest")] = "",
        trade_date: Annotated[str, InjectedState("trade_date")] = "",
    ) -> str:
        """Retrieve a company fundamentals overview (valuation, margins, balance-sheet ratios)."""
        date = as_of(curr_date, trade_date)
        if store is not None and date and is_historical(date):
            stored = stored_fundamentals(store, ticker, date)
            if stored:
                return stored
        return guarded(
            "get_fundamentals",
            lambda: sources.call(
                "fundamentals",
                {
                    "yfinance": lambda: sources.yahoo.fundamentals(ticker, date),
                    "alpha_vantage": lambda: sources.alpha_vantage.get_fundamentals(
                        ticker, date
                    ),
                    "robinhood": lambda: sources.robinhood.fundamentals(ticker, date),
                },
            ),
        )

    @tool
    def get_insider_transactions(
        ticker: Annotated[str, InjectedState("company_of_interest")] = "",
        trade_date: Annotated[str, InjectedState("trade_date")] = "",
    ) -> str:
        """Retrieve insider transactions for the company under analysis."""
        return guarded(
            "get_insider_transactions",
            lambda: sources.call(
                "insider",
                {
                    "yfinance": lambda: sources.yahoo.insider_transactions(
                        ticker, trade_date or None
                    ),
                    "alpha_vantage": lambda: (
                        sources.alpha_vantage.get_insider_transactions(
                            ticker, trade_date or None
                        )
                    ),
                },
            ),
        )

    tools = [
        get_fundamentals,
        _statement_tool(
            sources,
            "balance_sheet",
            "Retrieve balance sheet data for the company under analysis.",
        ),
        _statement_tool(
            sources,
            "cashflow",
            "Retrieve cash flow statement data for the company under analysis.",
        ),
        _statement_tool(
            sources,
            "income_statement",
            "Retrieve income statement data for the company under analysis.",
        ),
        get_insider_transactions,
    ]
    tools += _robinhood_fundamentals_tools(sources)
    if store is not None:
        tools.append(_entity_links_tool(store))
    return tuple(tools)


def _statement_tool(sources: DataSources, kind: str, doc: str):
    """``get_<kind>``: one financial statement, from the first vendor that has it."""

    def run(
        freq: Annotated[str, "Reporting frequency: annual or quarterly"] = "quarterly",
        curr_date: Annotated[
            str | None, "Current date you are trading at, yyyy-mm-dd"
        ] = None,
        ticker: Annotated[str, InjectedState("company_of_interest")] = "",
        trade_date: Annotated[str, InjectedState("trade_date")] = "",
    ) -> str:
        date = as_of(curr_date, trade_date)
        return guarded(
            f"get_{kind}",
            lambda: first_available(
                "statement",
                sources.statement_sources(ticker, kind, freq or "quarterly", date),
            ),
        )

    run.__name__ = f"get_{kind}"
    run.__doc__ = doc
    return tool(run)


def _robinhood_fundamentals_tools(sources: DataSources) -> list:
    """Fundamentals extras that need the Robinhood data source; empty when it is off."""
    if sources.robinhood is None:
        return []

    @tool
    def get_earnings_history(
        curr_date: Annotated[str, "Current date you are trading at, yyyy-mm-dd"],
        ticker: Annotated[str, InjectedState("company_of_interest")] = "",
        trade_date: Annotated[str, InjectedState("trade_date")] = "",
    ) -> str:
        """Retrieve the company's recent quarterly earnings reports: report date, EPS estimate, EPS actual and
        surprise, plus the next scheduled report when analysing today."""
        date = as_of(curr_date, trade_date) or trade_date
        return guarded(
            "get_earnings_history", lambda: sources.robinhood.earnings(ticker, date)
        )

    @tool
    def get_reported_financials(
        freq: Annotated[str, "Reporting frequency: annual or quarterly"] = "quarterly",
        curr_date: Annotated[
            str | None, "Current date you are trading at, yyyy-mm-dd"
        ] = None,
        ticker: Annotated[str, InjectedState("company_of_interest")] = "",
        trade_date: Annotated[str, InjectedState("trade_date")] = "",
    ) -> str:
        """Retrieve reported revenue, gross profit, net income and net margin by fiscal period, for growth and
        margin trends."""
        date = as_of(curr_date, trade_date) or trade_date
        return guarded(
            "get_reported_financials",
            lambda: sources.robinhood.financials(ticker, freq, date),
        )

    @tool
    def get_analyst_ratings(
        curr_date: Annotated[str, "Current date you are trading at, yyyy-mm-dd"],
        ticker: Annotated[str, InjectedState("company_of_interest")] = "",
        trade_date: Annotated[str, InjectedState("trade_date")] = "",
    ) -> str:
        """Retrieve the analyst Buy/Hold/Sell breakdown and price-target range (today only)."""
        date = as_of(curr_date, trade_date) or trade_date
        return guarded(
            "get_analyst_ratings",
            lambda: sources.robinhood.analyst_ratings(ticker, date or None),
        )

    return [get_earnings_history, get_reported_financials, get_analyst_ratings]


def _entity_links_tool(store: Repository):
    """``get_entity_links``: the company's links to the other followed companies."""

    @tool
    def get_entity_links(
        curr_date: Annotated[str, "Current date you are trading at, yyyy-mm-dd"],
        ticker: Annotated[str, InjectedState("company_of_interest")] = "",
        trade_date: Annotated[str, InjectedState("trade_date")] = "",
    ) -> str:
        """Retrieve how the company is linked to the other companies the platform follows:
        shared sector and industry, shared top holders, politicians' disclosed trades, and
        news naming another followed company (tagged supply, customer, partner, competitor
        or mention). Built from stored documents known by the date."""
        from .entity_graph import entity_links

        date = as_of(curr_date, trade_date) or trade_date
        return guarded("get_entity_links", lambda: entity_links(store, ticker, date))

    return get_entity_links


def build_robinhood_market_tools(sources: DataSources) -> tuple:
    """Market Analyst extras that need the Robinhood data source; empty when it is off."""
    if sources.robinhood is None:
        return ()

    @tool
    def get_technical_indicator(  # noqa: PLR0913 - the tool's schema args plus the two injected state fields
        indicator: Annotated[
            str,
            "One of: ema, sma, rsi, momentum, roc, cci, williams_r, atr, mfi, adx, "
            "donchian_channels, bollinger_bands, macd, keltner_channels, supertrend, vwap, "
            "obv, pivot_points",
        ],
        curr_date: Annotated[str, "Current date you are trading at, yyyy-mm-dd"],
        look_back_days: Annotated[int, "How many recent daily values to return"] = 20,
        period: Annotated[
            int | None, "Lookback period in bars; omit for the indicator's default"
        ] = None,
        ticker: Annotated[str, InjectedState("company_of_interest")] = "",
        trade_date: Annotated[str, InjectedState("trade_date")] = "",
    ) -> str:
        """Compute a daily technical indicator over split-adjusted bars ending on the analysis date
        (server-side, from Robinhood). Use it to cross-check get_indicators, not to replace it."""
        from ...data.vendors.robinhood import IndicatorQuery

        date = as_of(curr_date, trade_date) or trade_date
        return guarded(
            "get_technical_indicator",
            lambda: sources.robinhood.technical_indicator(
                ticker,
                IndicatorQuery(
                    indicator, date, min(max(look_back_days, 1), 120), period
                ),
            ),
        )

    return (get_technical_indicator,)


@dataclass
class SentimentFeeds:
    """The three blocks the sentiment analyst reads: news, StockTwits and Reddit.

    Each source is trimmed to the analysis window; a source that is off or failing
    becomes an explicit placeholder, never an empty block. With a ``store``, news
    ingested earlier is served first, as ``get_news`` does.
    """

    sources: DataSources
    store: Repository | None = None

    def news(self, ticker: str, start: str, end: str) -> str:
        stored = (
            stored_news(self.store, ticker, start, end)
            if self.store is not None
            else None
        )
        if stored:
            return stored
        return guarded(
            "get_news",
            lambda: self.sources.call(
                "news",
                {
                    "yfinance": lambda: self.sources.yahoo.news(ticker, start, end),
                    "alpha_vantage": lambda: self.sources.alpha_vantage.get_news(
                        ticker, start, end
                    ),
                },
                self.sources.news_order("news", end),
            ),
        )

    def collect(self, ticker: str, start: str, end: str) -> tuple[str, str, str]:
        screen = (
            self.sources.screen_factory(ticker) if self.sources.screen_factory else None
        )
        if self.sources.stocktwits is None:
            stocktwits = "<unavailable: StockTwits is switched off for this run>"
        else:
            stocktwits = _safe(
                "StockTwits",
                lambda: self.sources.stocktwits.fetch_stocktwits_messages(
                    ticker, limit=30, window=DateRange(start, end), screen=screen
                ),
            )
        if self.sources.reddit is None:
            reddit = "<unavailable: Reddit is switched off for this run>"
        else:
            reddit = _safe(
                "Reddit",
                lambda: self.sources.reddit.fetch_reddit_posts(
                    ticker, window=DateRange(start, end), screen=screen
                ),
            )
        return self.news(ticker, start, end), stocktwits, reddit


def _safe(name: str, call: Callable[[], str]) -> str:
    try:
        return call()
    except Exception as exc:  # noqa: BLE001 - the vendors degrade to text; anything else must not end the run
        return f"<unavailable: {name} could not be read ({type(exc).__name__}: {exc})>"
