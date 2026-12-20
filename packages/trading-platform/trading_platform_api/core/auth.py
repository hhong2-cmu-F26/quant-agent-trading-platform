"""Bearer-token guard for state-changing API requests.

Reads stay open so the dashboard and health checks work without a token. Every
other method needs ``Authorization: Bearer $TRADING_PLATFORM_API_TOKEN``. With no
token configured the guard lets requests through, except when a live broker is
configured: then it refuses them, so a live deployment cannot run unauthenticated.
"""

from __future__ import annotations

import hmac
import os

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
SIMULATED_BROKERS = {"", "mock", "mock_robinhood", "paper"}


class ApiTokenMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, token: str | None = None, broker_mode: str | None = None):
        super().__init__(app)
        self.token = (
            token if token is not None else os.getenv("TRADING_PLATFORM_API_TOKEN", "")
        )
        mode = (
            broker_mode
            if broker_mode is not None
            else os.getenv("TRADING_PLATFORM_BROKER_GATEWAY", "mock")
        )
        self.live = mode.strip().lower() not in SIMULATED_BROKERS

    async def dispatch(self, request: Request, call_next):
        if request.method in SAFE_METHODS:
            return await call_next(request)
        if not self.token:
            if self.live:
                return JSONResponse(
                    {
                        "detail": "a live broker is configured: set TRADING_PLATFORM_API_TOKEN "
                        "before the API accepts changes"
                    },
                    status_code=503,
                )
            return await call_next(request)
        header = request.headers.get("authorization", "")
        scheme, _, supplied = header.partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(
            supplied.strip().encode(), self.token.encode()
        ):
            return JSONResponse(
                {"detail": "missing or invalid API token"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        request.state.token_verified = True
        return await call_next(request)
