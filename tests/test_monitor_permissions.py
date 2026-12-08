import json
from contextlib import closing
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from guanwei.interfaces import api
from guanwei.monitoring import probes, store
from guanwei.storage.database import connect


def test_target_scoped_monitor_reads_and_verified_claim(tmp_path, monkeypatch):
    db_path = tmp_path / "monitor.sqlite"
    monkeypatch.setattr(api, "DB", db_path)
    monkeypatch.setenv("AGENT_WORKER_COUNT", "1")
    token = "test-proxy-identity-token-for-local-tests"
    grants = {
        "alice": {"view": ["configured", "reader"], "claim": ["archived"]},
        "observer": {"view": ["archived"]},
        "admin": {"view": ["*"], "claim": ["*"], "knowledge": True},
        "guest": {},
    }
    access_file = tmp_path / "access.json"
    access_file.write_text(json.dumps({"users": grants}), encoding="utf-8")
    monkeypatch.setenv("GUANWEI_ACCESS_CONFIG", str(access_file))
    monkeypatch.setenv("GUANWEI_PROXY_TOKEN", token)
    monitor_file = tmp_path / "monitor.json"
    targets = [{"name": name, "url": "http://127.0.0.1/health"} for name in ["configured", "private-api"]]
    monitor_file.write_text(json.dumps({"targets": targets}), encoding="utf-8")
    monkeypatch.setenv("GUANWEI_MONITOR_CONFIG", str(monitor_file))
    monkeypatch.setattr(probes, "probe_async", AsyncMock(return_value=(True, "HTTP 200")))

    def actor(name):
        return {"X-Forwarded-User": name, "X-Guanwei-Proxy-Token": token}

    def probe(name, healthy, at):
        store.record(db_path, name, healthy, "probe", failures=1, recoveries=1, now=at)

    with TestClient(api.app) as client:
        probe("archived", False, 1)
        probe("reader", False, 1)
        # A newer burst of incidents in another team must not displace our rows.
        for tick in range(32):
            probe("private-team", False, 2 * tick + 2)
            probe("private-team", True, 2 * tick + 3)
        with closing(connect(db_path)) as db, db:
            for table in ["monitor_targets", "monitor_incidents", "monitor_events"]:
                # Exercise databases populated before credentials were masked at write time.
                db.execute(f"UPDATE {table} SET evidence=? WHERE target='archived'", ("HTTP 503 password=legacy-value",))
            archive_id = db.execute("SELECT id FROM monitor_incidents WHERE target='archived'").fetchone()[0]
            hidden_id = db.execute("SELECT id FROM monitor_incidents WHERE target='private-team' LIMIT 1").fetchone()[0]
        archive = f"/monitor/incidents/{archive_id}"
        hidden = f"/monitor/incidents/{hidden_id}"
        alice = actor("alice")
        status = client.get("/monitor/status", headers=alice)
        assert status.is_success
        assert all(value not in status.text for value in ("private-api", "private-team", "legacy-value"))
        visible = status.json()
        assert visible["configured_targets"] == ["configured"]
        assert visible["claim_targets"] == ["archived"]
        assert visible["identity"] == {"local": False, "subject": "alice", "knowledge": False}
        for key in ["incidents", "events"]:
            assert {row["target"] for row in visible[key]} == {"archived", "reader"}
        for key in ["targets", "incidents", "events"]:
            row = next(r for r in visible[key] if r["target"] == "archived")
            assert row["evidence"] == "HTTP 503 password=***"
        assert len(client.get("/monitor/status", headers=actor("admin")).json()["incidents"]) == 30
        empty = client.get("/monitor/status", headers=actor("guest")).json()
        assert all(empty[key] == [] for key in ["configured_targets", "claim_targets", "targets", "incidents", "events"])

        for method, suffix, args in [("get", "", {}), ("post", "/ack", {"json": {}})]:
            call = getattr(client, method)
            denied = call(hidden + suffix, headers=alice, **args)
            unknown = call("/monitor/incidents/999999" + suffix, headers=alice, **args)
            assert denied.status_code == unknown.status_code == 404 and denied.json() == unknown.json()
        assert client.post(archive + "/ack", headers=actor("observer"), json={}).status_code == 403
        assert client.post(archive + "/ack", headers=alice, json={"owner": "admin"}).status_code == 422
        detail = client.get(archive, headers=alice)
        assert detail.is_success and detail.json()["acknowledged_by"] is None and "legacy-value" not in detail.text
        claimed = client.post(archive + "/ack", headers=alice, json={})
        assert claimed.is_success and claimed.json()["acknowledged_by"] == "alice"
        assert "legacy-value" not in claimed.text
        assert client.get(archive, headers=actor("observer")).json()["acknowledged_by"] == "alice"
        with closing(connect(db_path)) as db:
            reads = db.execute("SELECT actor,resource FROM security_audit WHERE action='incident.read' ORDER BY id").fetchall()
        assert reads == [("alice", str(archive_id)), ("observer", str(archive_id))]
