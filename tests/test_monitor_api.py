import pytest
from fastapi.testclient import TestClient

from guanwei.interfaces import api
from guanwei.monitoring import store


@pytest.fixture
def opened(tmp_path, monkeypatch):
    path = tmp_path / "monitor.db"
    monkeypatch.setattr(api, "DB", path)
    monkeypatch.delenv("GUANWEI_MONITOR_CONFIG", raising=False)
    monkeypatch.setenv("AGENT_WORKER_COUNT", "1")
    with TestClient(api.app) as client:
        store.record(path, "orders", False, "HTTP 503", failures=1, recoveries=1, now=1)
        incident, = client.get("/monitor/status").json()["incidents"]
        yield client, path, f"/monitor/incidents/{incident['id']}"


def test_read_only_detail_and_claim_conflict(opened):
    client, _, url = opened
    initial = client.get(url).json()
    assert initial["acknowledged_at"] is None
    assert client.get(url + "/ack?owner=Alice").status_code == 405
    assert client.get(url).json() == initial

    first = client.post(url + "/ack", json={"owner": "  林同学  "}, headers={"Origin": str(client.base_url).rstrip("/")})
    assert first.status_code == 200
    assert first.json()["acknowledged_by"] == "林同学" and first.json()["acknowledged_at"] > 0
    assert first.json()["recovered_at"] is None
    replay = client.post(url + "/ack", json={"owner": "林同学"})
    assert replay.status_code == 200 and replay.json() == first.json()
    conflict = client.post(url + "/ack", json={"owner": "Alice"})
    assert conflict.status_code == 409 and "林同学" in conflict.json()["detail"]
    assert client.get(url).json() == first.json()


def test_unknown_and_recovered_incidents(opened):
    client, path, url = opened
    assert client.get("/monitor/incidents/9999").status_code == 404
    assert client.post("/monitor/incidents/9999/ack", json={"owner": "Alice"}).status_code == 404
    assert client.get("/monitor/incidents/9223372036854775808").status_code == 422
    store.record(path, "orders", True, "HTTP 200", failures=1, recoveries=1, now=2)
    response = client.post(url + "/ack", json={"owner": "Alice"})
    assert response.status_code == 409 and "恢复" in response.json()["detail"]
    assert client.get(url).json()["acknowledged_by"] is None


@pytest.mark.parametrize("payload", [
    {}, {"owner": 123}, {"owner": None}, {"owner": "   "}, {"owner": "x" * 81},
    {"owner": "A\tB"}, {"owner": "Alice\n"}, {"owner": "A\u202eB"}, {"owner": "a", "role": "admin"},
])
def test_rejects_invalid_display_names(opened, payload):
    client, _, url = opened
    assert client.post(url + "/ack", json=payload).status_code == 422
    assert client.get(url).json()["acknowledged_by"] is None


def test_rejects_cross_origin_and_non_json_writes(opened):
    client, _, url = opened
    for headers in ({"Origin": "https://other.example"}, {"Sec-Fetch-Site": "cross-site"}, {"Origin": "null"}):
        assert client.post(url + "/ack", headers=headers, json={"owner": "Alice"}).status_code == 403
    assert client.post(url + "/ack", data={"owner": "Alice"}).status_code == 415
    assert client.post(url + "/ack", content=b'{"owner": "Alice"}').status_code == 415
    assert client.get(url).json()["acknowledged_by"] is None
