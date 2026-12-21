"""Static adapter contract. This never grants consent or changes automation mode."""

from dataclasses import dataclass, asdict

READ = (
    "get_accounts",
    "get_portfolio",
    "get_equity_positions",
    "get_equity_quotes",
    "get_equity_tradability",
    "get_equity_orders",
)
TRADE = (
    "review_equity_order",
    "place_equity_order",
    "cancel_equity_order",
    "review_advanced_order",
    "place_advanced_order",
    "cancel_advanced_order",
    "get_advanced_orders",
    "get_trade_approvals",
    "get_trade_approval_setting",
    "decline_trade_approval",
)
REPORT = ("get_realized_pnl", "get_pnl_trade_history")


@dataclass(frozen=True)
class Capabilities:
    reads: bool = False
    paper: bool = False
    live: bool = False
    instruments: tuple[str, ...] = ()
    required_tools: tuple[str, ...] = ()

    def describe(self):
        return {
            **asdict(self),
            "support": {
                k: k in self.instruments for k in ("equity", "option", "cn_equity")
            },
        }

    def require(self, instrument):
        if (
            not (self.paper or self.live)
            or instrument not in self.instruments
            or instrument != "equity"
        ):
            raise ValueError(f"unsupported broker instrument: {instrument}")


SIMULATED = Capabilities(reads=True, paper=True, instruments=("equity",))
ROBINHOOD = Capabilities(
    reads=True, live=True, instruments=("equity",), required_tools=READ + TRADE + REPORT
)
