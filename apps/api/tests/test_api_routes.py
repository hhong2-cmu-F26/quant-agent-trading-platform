from fastapi.testclient import TestClient


def test_literal_agent_routes_are_not_captured_by_agent_id(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADING_PLATFORM_DB_PATH", str(tmp_path / "api.db"))
    import importlib

    import trading_platform_api.main as main

    client = TestClient(importlib.reload(main).app)
    assert client.get("/agents/tasks").status_code == 200
    assert client.get("/agents/messages").status_code == 200
    agent = client.post("/agents", json={"name": "a", "role": "execution"}).json()
    assert client.get(f"/agents/{agent['id']}").json()["name"] == "a"
    assert client.get("/agents/agent_missing").status_code == 404
