import asyncio
import json
import time
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from guanwei.interfaces import api
from guanwei.monitoring import feishu
from guanwei.tasks import worker


@pytest.fixture
def health_endpoint():
    healthy = Event()

    class HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            status = (200 if healthy.is_set() else 503) if self.path == "/health" else 404
            self.send_response(status)
            self.end_headers()

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), HealthHandler) as server:
        server_thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        server_thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/health", healthy
        finally:
            server.shutdown()
            server_thread.join()


def wait_for_status(client, condition):
    deadline = time.monotonic() + 12
    while True:
        response = client.get("/monitor/status")
        response.raise_for_status()
        status = response.json()
        if condition(status):
            return status
        if time.monotonic() >= deadline:
            pytest.fail(f"Timed out waiting for monitoring transition: {status}")
        time.sleep(0.1)


def test_monitoring_disabled(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "DB", tmp_path / "tasks.db")
    monkeypatch.delenv("GUANWEI_MONITOR_CONFIG", raising=False)
    monkeypatch.setenv("AGENT_WORKER_COUNT", "1")
    with TestClient(api.app) as client:
        status = client.get("/monitor/status").json()
        assert not status["enabled"] and not status["running"]
        assert status["configured_targets"] == status["targets"] == status["events"] == []
        page = client.get("/monitor")
        assert page.status_code == 200 and "/monitor/status" in page.text
        assert 'href="/monitor"' in client.get("/").text


def test_open_restart_and_recover_via_real_probe(tmp_path, monkeypatch, health_endpoint):
    url, healthy = health_endpoint
    config_file = tmp_path / "monitor.json"
    config_file.write_text(json.dumps({
        "interval_seconds": 1, "failure_threshold": 2, "recovery_threshold": 2,
        "live_diagnosis": True,
        "targets": [{"name": "orders", "url": url, "log_file": "orders.log"}],
    }), encoding="utf-8")
    (tmp_path / "orders.log").write_text("ERROR database pool exhausted\n", encoding="utf-8")
    monkeypatch.setenv("GUANWEI_MONITOR_CONFIG", str(config_file))
    monkeypatch.setenv("AGENT_WORKER_COUNT", "1")
    monkeypatch.setattr(api, "DB", tmp_path / "tasks.db")

    # Only the model boundary is simulated. The worker, probes, local
    # notifications, database, API and application lifespan all run normally.
    diagnosis_logs = []

    def diagnose(client, model, question, log, **kwargs):
        diagnosis_logs.append(log)
        return {"answer": "test diagnosis"}

    monkeypatch.setattr(worker, "create_client", nullcontext)
    monkeypatch.setattr(worker, "run_agent", diagnose)
    with TestClient(api.app) as client:
        status = wait_for_status(client, lambda s: s["events"] and s["events"][0]["delivered_at"] is not None)
        assert status["running"] and status["configured_targets"] == ["orders"]
        incident, = status["incidents"]
        opened, = status["events"]
        assert opened["kind"] == "opened" and incident["recovered_at"] is None
        assert "HTTP 503" in incident["evidence"] and "database pool exhausted" in incident["evidence"]
        assert status["targets"][0]["open_incident_id"] == incident["id"]
        last_checked = status["targets"][0]["checked_at"]

    # Recheck the still-failing endpoint after a real stop/start on the same DB.
    with TestClient(api.app) as client:
        status = wait_for_status(client, lambda s: s["targets"][0]["checked_at"] > last_checked)
        assert status["incidents"] == [incident] and status["events"] == [opened]
        healthy.set()
        status = wait_for_status(client, lambda s: len(s["events"]) == 2 and all(
            event["delivered_at"] is not None for event in s["events"]))
        closed, = status["incidents"]
        assert closed["id"] == incident["id"] and closed["recovered_at"] is not None
        assert closed["evidence"] == incident["evidence"] and "HTTP 200" in closed["recovery_evidence"]
        assert status["targets"][0]["healthy"] and status["targets"][0]["open_incident_id"] is None
        assert {e["kind"] for e in status["events"]} == {"opened", "recovered"}
        assert all(e["incident_id"] == closed["id"] and e["attempts"] == 1 for e in status["events"])
        result = client.get("/tasks/" + closed["diagnosis_task_id"]).json()
        assert result["state"] == "done" and result["result"]["answer"] == "test diagnosis"
        assert diagnosis_logs == [incident["evidence"]]


@pytest.fixture
def feishu_flow(tmp_path, monkeypatch, health_endpoint):
    url, healthy = health_endpoint
    webhook = "https://feishu.invalid/bot/test"
    config = tmp_path / "monitor.json"
    config.write_text(json.dumps({
        "targets": [{"name": "orders", "url": url}],
        "interval_seconds": 1, "failure_threshold": 1, "recovery_threshold": 1,
        "reminder_after_seconds": 1, "notification_channel": "feishu",
        "monitor_url": "https://ops.example/monitor", "live_diagnosis": False,
    }), encoding="utf-8")
    monkeypatch.setenv("GUANWEI_MONITOR_CONFIG", str(config))
    monkeypatch.setenv("GUANWEI_FEISHU_WEBHOOK_URL", webhook)
    monkeypatch.setenv("AGENT_WORKER_COUNT", "1")
    monkeypatch.setattr(api, "DB", tmp_path / "tasks.db")

    def capture(before_accept):
        accepted = []

        async def receive(request):
            assert request.method == "POST" and str(request.url) == webhook
            payload = json.loads(request.content)
            assert payload["msg_type"] == "interactive"
            card = payload["card"]
            title = card["header"]["title"]["content"]
            button, = card["elements"][1]["actions"]
            await before_accept(title)
            accepted.append((title, button["url"], time.monotonic()))
            return httpx.Response(200, json={"code": 0})

        # Replace the Feishu module's reference only. The health probe must still
        # connect to a real local socket through its own httpx transport.
        fake_httpx = SimpleNamespace(**dict(vars(httpx), AsyncHTTPTransport=lambda: httpx.MockTransport(receive)))
        monkeypatch.setattr(feishu, "httpx", fake_httpx)
        return accepted

    return healthy, capture


def test_feishu_delayed_open_reminder_ack_and_recovery(feishu_flow):
    healthy, capture = feishu_flow
    started = Event()
    release = Event()

    async def delay_open(title):
        if "故障告警" in title:
            started.set()
            while not release.is_set():
                await asyncio.sleep(0.02)

    accepted = capture(delay_open)
    with TestClient(api.app) as client:
        try:
            assert started.wait(5)
            # Failure persists for longer than the reminder interval while the
            # opening card is still in flight. No reminder should exist yet.
            status = wait_for_status(client, lambda s: s["targets"] and
                                     s["targets"][0]["checked_at"] > s["incidents"][0]["opened_at"] + 1)
            opening, = status["events"]
            assert opening["kind"] == "opened" and opening["delivered_at"] is None
        finally:
            release.set()
        status = wait_for_status(client, lambda s: len(s["events"]) == 2 and
                                 all(e["delivered_at"] is not None for e in s["events"]))
        incident, = status["incidents"]
        incident_id = incident["id"]
        assert incident["diagnosis_task_id"] is None and incident["recovered_at"] is None
        assert accepted[1][2] - accepted[0][2] >= 0.99
        assert "故障告警" in accepted[0][0] and "未认领提醒" in accepted[1][0]
        expected_url = f"https://ops.example/monitor#incident-{incident_id}"
        assert all(url == expected_url for _, url, _ in accepted)
        assert client.get(urlsplit(expected_url).path).is_success
        detail = f"/monitor/incidents/{incident_id}"
        assert client.get(detail).json()["id"] == incident_id
        reminded_at = next(e["delivered_at"] for e in status["events"] if e["kind"] == "reminder")
        status = wait_for_status(client, lambda s: s["targets"][0]["checked_at"] >= reminded_at + 2)
        assert len(status["events"]) == len(accepted) == 2
        ack = client.post(detail + "/ack", json={"owner": "张工"})
        ack.raise_for_status()
        acknowledged = client.get("/monitor/status").json()["incidents"][0]
        assert acknowledged["acknowledged_by"] == "张工" and acknowledged["acknowledged_at"] is not None
        assert acknowledged["recovered_at"] is None
        healthy.set()
        status = wait_for_status(client, lambda s: any(
            e["kind"] == "recovered" and e["delivered_at"] is not None for e in s["events"]))
        assert sorted(e["kind"] for e in status["events"]) == ["opened", "recovered", "reminder"]
        assert all(e["attempts"] == 1 for e in status["events"])
        assert len(accepted) == 3 and "服务恢复" in accepted[-1][0] and accepted[-1][1] == expected_url
        recovered = client.get(detail).json()
        assert recovered["acknowledged_by"] == "张工" and recovered["recovered_at"] is not None


def test_recovery_with_unacknowledged_failed_feishu_reminder(feishu_flow):
    healthy, capture = feishu_flow

    async def timeout_on_reminder(title):
        if "未认领提醒" in title:
            raise httpx.ReadTimeout("simulated Feishu timeout")

    accepted = capture(timeout_on_reminder)
    with TestClient(api.app) as client:
        status = wait_for_status(client, lambda s: any(
            e["kind"] == "reminder" and e["attempts"] >= 1 for e in s["events"]))
        incident, = status["incidents"]
        assert incident["acknowledged_at"] is None
        reminder = next(e for e in status["events"] if e["kind"] == "reminder")
        assert reminder["delivered_at"] is None and reminder["cancelled_at"] is None
        healthy.set()
        status = wait_for_status(client, lambda s: any(
            e["kind"] == "recovered" and e["delivered_at"] is not None for e in s["events"]))
        events = {e["kind"]: e for e in status["events"]}
        assert len(events) == len(status["events"]) == 3
        assert events["reminder"]["cancelled_at"] is not None
        assert events["reminder"]["delivered_at"] is None and events["reminder"]["attempts"] == 1
        assert events["opened"]["delivered_at"] is not None
        assert len(accepted) == 2 and "故障告警" in accepted[0][0] and "服务恢复" in accepted[1][0]
