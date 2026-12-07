from fastapi import FastAPI
from fastapi.testclient import TestClient

from trading_platform_api.core.auth import ApiTokenMiddleware


def client(token="", broker_mode="mock"):
    app = FastAPI()
    app.add_middleware(ApiTokenMiddleware, token=token, broker_mode=broker_mode)

    @app.get("/thing")
    def read():
        return {"ok": True}

    @app.post("/thing")
    def write():
        return {"ok": True}

    return TestClient(app)


def test_reads_are_open_and_writes_need_the_token():
    c = client(token="s3cret")
    assert c.get("/thing").status_code == 200
    assert c.post("/thing").status_code == 401
    assert (
        c.post("/thing", headers={"Authorization": "Bearer wrong"}).status_code == 401
    )
    assert (
        c.post("/thing", headers={"Authorization": "Bearer s3cret"}).status_code == 200
    )


def test_no_token_is_allowed_only_with_a_simulated_broker():
    assert client(broker_mode="paper").post("/thing").status_code == 200
    live = client(broker_mode="robinhood_mcp")
    assert live.post("/thing").status_code == 503
    assert live.get("/thing").status_code == 200
