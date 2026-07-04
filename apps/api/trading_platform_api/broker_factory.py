from __future__ import annotations

import os

from .broker import BrokerGateway, HTTPMCPTransport, MockRobinhoodGateway, RobinhoodMCPGateway


def build_broker_gateway_from_env() -> BrokerGateway:
    mode = os.getenv("TRADING_PLATFORM_BROKER_GATEWAY", "mock").strip().lower()
    if mode in {"", "mock", "mock_robinhood"}:
        return MockRobinhoodGateway()
    if mode in {"robinhood_mcp", "mcp", "robinhood"}:
        endpoint = os.getenv("ROBINHOOD_MCP_ENDPOINT", RobinhoodMCPGateway.MCP_ENDPOINT)
        token = os.getenv("ROBINHOOD_MCP_TOKEN") or os.getenv("TRADING_PLATFORM_MCP_TOKEN")
        timeout = float(os.getenv("ROBINHOOD_MCP_TIMEOUT_SECONDS", "30"))
        return RobinhoodMCPGateway(HTTPMCPTransport(endpoint, access_token=token, timeout_seconds=timeout))
    raise ValueError(f"unsupported broker gateway mode: {mode}")
