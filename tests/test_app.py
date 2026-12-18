import importlib

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("WEBHOOK_SECRET", "s")
    monkeypatch.setenv("DRY_RUN", "true")
    monkeypatch.setenv("STATE_FILE", str(tmp_path / "state.json"))
    import app
    importlib.reload(app)
    return TestClient(app.app)


def send(client, action, secret="s"):
    return client.post("/webhook", json={"secret": secret, "action": action,
                                         "symbol": "ETH_USDT", "price": 2000})


def sides(resp):
    return [r["order"]["side"] for r in resp.json()["results"]]


def test_health(client):
    assert client.get("/").json() == {"ok": True, "dry_run": True}


def test_bad_secret_rejected(client):
    assert send(client, "buy", secret="wrong").status_code == 401


def test_buy_then_flip_then_close(client):
    assert sides(send(client, "buy")) == [1]          # open long
    assert sides(send(client, "buy")) == []           # already long: nothing
    assert sides(send(client, "sell")) == [4, 3]      # close long, open short
    assert sides(send(client, "close")) == [2]        # close short


def test_stop_loss_on_long(client):
    order = send(client, "buy").json()["results"][0]["order"]
    assert order["stopLossPrice"] == 1970.0           # 1.5% below 2000