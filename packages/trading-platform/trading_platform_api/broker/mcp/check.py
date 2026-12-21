"""Check the configured broker MCP server: handshake, then compare its tools with the adapter's.

    python -m trading_platform_api.broker.mcp.check

Reads the same environment as the API (TRADING_PLATFORM_BROKER_GATEWAY=robinhood_mcp,
ROBINHOOD_MCP_*). It only lists tools; it never calls one. Exit code 0 when every tool
the adapter uses is offered, 1 when some are missing, 2 when the server could not be reached
or refused the credentials.
"""

from __future__ import annotations

import asyncio
import sys

from ..gateway import MCPTransportError, RobinhoodMCPGateway
from .client import MCPProtocolError
from ..factory import build_broker_gateway_from_env


def compare(offered: list[str]) -> tuple[list[str], list[str]]:
    missing = [name for name in RobinhoodMCPGateway.TOOL_NAMES if name not in offered]
    extra = sorted(set(offered) - set(RobinhoodMCPGateway.TOOL_NAMES))
    return missing, extra


def main() -> int:
    try:
        gateway = build_broker_gateway_from_env()
    except ValueError as exc:
        print(f"Broker configuration: {exc}")
        return 2
    if not isinstance(gateway, RobinhoodMCPGateway):
        print("TRADING_PLATFORM_BROKER_GATEWAY is not robinhood_mcp; nothing to check.")
        return 1
    transport = gateway.transport
    try:
        tools = asyncio.run(transport.list_tools())
    except (MCPTransportError, MCPProtocolError) as exc:
        print(f"Could not list the server's tools: {exc}")
        transport.close()
        return 2
    print(
        f"server: {transport.server_info or 'unnamed'}; protocol {transport.protocol_version}"
    )
    print("Declared instruments", gateway.capabilities.instruments)
    missing, extra = compare([t.get("name", "") for t in tools])
    for name in RobinhoodMCPGateway.TOOL_NAMES:
        print(f"  {'MISSING' if name in missing else 'ok':8} {name}")
    if extra:
        print("offered but unused: " + ", ".join(extra))
    transport.close()
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
