from __future__ import annotations

import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .api import (
    agents,
    broker,
    credit_evals,
    dashboard,
    desk,
    market_data,
    ops,
    orders,
    research,
    strategies,
)
from .core.auth import ApiTokenMiddleware

app = FastAPI(title="Quant Agent Trading Platform API")
# Added before CORS so CORS stays outermost and preflight requests never need a token.
app.add_middleware(ApiTokenMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        origin.strip()
        for origin in os.getenv(
            "TRADING_PLATFORM_CORS_ORIGINS",
            "http://localhost:3000,http://127.0.0.1:3000",
        ).split(",")
        if origin.strip()
    ],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# credit_evals comes before agents: its /agents/credit routes would otherwise be
# captured by /agents/{agent_id}.
for module in (
    ops,
    credit_evals,
    agents,
    broker,
    orders,
    strategies,
    dashboard,
    market_data,
    research,
    desk,
):
    app.include_router(module.router)
