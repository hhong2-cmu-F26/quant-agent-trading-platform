from __future__ import annotations

import os

from .broker import BrokerGateway, HTTPMCPTransport, MockRobinhoodGateway, RobinhoodMCPGateway


def build_broker_gateway_from_env(store=None) -> BrokerGateway:
    mode = os.getenv("TRADING_PLATFORM_BROKER_GATEWAY", "mock").strip().lower()
    if mode in {"", "mock", "mock_robinhood"}:
        return MockRobinhoodGateway()
    if mode == "paper":
        if store is None:
            raise ValueError("the paper gateway needs the repository to read stored bars")
        from .paper_broker import PaperGateway

        state_path = os.getenv("TRADING_PLATFORM_PAPER_STATE_PATH")
        if not state_path:
            db_path = getattr(store, "path", None)
            if db_path is None:
                raise ValueError("set TRADING_PLATFORM_PAPER_STATE_PATH for the paper gateway's book")
            state_path = os.path.splitext(str(db_path))[0] + ".paper.json"
        return PaperGateway(store, state_path,
                            starting_cash=float(os.getenv("TRADING_PLATFORM_PAPER_STARTING_CASH", "100000")))
    if mode in {"robinhood_mcp", "mcp", "robinhood"}:
        endpoint = os.getenv("ROBINHOOD_MCP_ENDPOINT", RobinhoodMCPGateway.MCP_ENDPOINT)
        token = os.getenv("ROBINHOOD_MCP_TOKEN") or os.getenv("TRADING_PLATFORM_MCP_TOKEN")
        timeout = float(os.getenv("ROBINHOOD_MCP_TIMEOUT_SECONDS", "30"))
        return RobinhoodMCPGateway(HTTPMCPTransport(endpoint, access_token=token, timeout_seconds=timeout))
    raise ValueError(f"unsupported broker gateway mode: {mode}")
