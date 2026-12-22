"""End-to-end tests for GitHub Webhook ingestion, HITL GitHub Issues API creation, probe recovery, and memory sync."""
from __future__ import annotations

from contextlib import closing
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from threading import Event, Thread

from fastapi.testclient import TestClient
import httpx
import pytest

from guanwei.agent import actions
from guanwei.interfaces import api
from guanwei.memory import long_term
from guanwei.monitoring import store as monitor_store
from guanwei.security.access import AccessPolicy
from guanwei.security.redis_guard import reset_redis_guard
from guanwei.storage import database, task_store


def _sign_github_payload(raw_bytes: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), raw_bytes, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def test_github_webhook_hmac_verification_idempotency_and_debounce(tmp_path: Path, monkeypatch):
    """Verify POST /webhooks/github verifies X-Hub-Signature-256, deduplicates deliveries, and debounces storms."""
    reset_redis_guard()
    db_path = tmp_path / "webhook.db"
    database.initialize_all_tables(db_path)
    monkeypatch.setattr(api, "DB", db_path)
    monkeypatch.setattr(api.app.state, "monitor_db", db_path, raising=False)
    monkeypatch.setattr(api.app.state, "access_policy", AccessPolicy(), raising=False)
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "whsec_unit_test_secret_999")
    monkeypatch.setenv("GUANWEI_ALERT_DEBOUNCE_SECONDS", "60")

    failed_run_payload = {
        "action": "completed",
        "repository": {"full_name": "jefferyjfy/weiguan"},
        "workflow_run": {
            "id": 8801,
            "name": "CI Pytest",
            "head_branch": "main",
            "head_sha": "a1b2c3d4e5f6",
            "status": "completed",
            "conclusion": "failure",
            "html_url": "https://github.com/jefferyjfy/weiguan/actions/runs/8801",
            "failure_log": "STEP Pytest\ntests/test_api.py:44: AssertionError: expected 202 got 500\n",
        },
    }
    raw_bytes = json.dumps(failed_run_payload, ensure_ascii=False).encode("utf-8")
    valid_sig = _sign_github_payload(raw_bytes, "whsec_unit_test_secret_999")

    with closing(TestClient(api.app)) as client:
        # 1. Invalid signature -> 401
        bad = client.post(
            "/webhooks/github",
            content=raw_bytes,
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "workflow_run",
                "X-GitHub-Delivery": "deliv-bad",
                "X-Hub-Signature-256": "sha256=" + ("0" * 64),
            },
        )
        assert bad.status_code == 401

        # 2. Valid signature -> 202 enqueued
        ok = client.post(
            "/webhooks/github",
            content=raw_bytes,
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "workflow_run",
                "X-GitHub-Delivery": "deliv-001",
                "X-Hub-Signature-256": valid_sig,
            },
        )
        assert ok.status_code == 202
        body_1 = ok.json()
        assert body_1["status"] == "enqueued"
        task_id = body_1["task_id"]
        assert task_store.lookup(task_id, db_path)["state"] == "queued"

        # 3. Exact retry with same X-GitHub-Delivery -> duplicate_delivery returning same task_id
        retry = client.post(
            "/webhooks/github",
            content=raw_bytes,
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "workflow_run",
                "X-GitHub-Delivery": "deliv-001",
                "X-Hub-Signature-256": valid_sig,
            },
        )
        assert retry.status_code == 200
        assert retry.json()["status"] == "duplicate_delivery"
        assert retry.json()["task_id"] == task_id

        # 4. New delivery ID with identical failure within debounce window -> 202 debounced (no queue flood!)
        storm = client.post(
            "/webhooks/github",
            content=raw_bytes,
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "workflow_run",
                "X-GitHub-Delivery": "deliv-002",
                "X-Hub-Signature-256": valid_sig,
            },
        )
        assert storm.status_code == 202
        assert storm.json()["status"] == "debounced"


def test_hitl_approval_calls_real_github_issues_api_redacts_secrets_and_updates_experience_base(
    tmp_path: Path, monkeypatch
):
    """Human confirmation sends real httpx POST /repos/{owner}/{repo}/issues and updates error-signature memory."""
    db_path = tmp_path / "hitl_gh.db"
    database.initialize_all_tables(db_path)

    monkeypatch.setenv("GITHUB_TOKEN", "ghp_testRealDispatchToken987654321")
    monkeypatch.setenv("GITHUB_REPO", "jefferyjfy/weiguan")

    # Auto-propose ticket draft from high-confidence diagnosis containing a secret in evidence.
    draft = actions.auto_propose_ticket_from_diagnosis(
        db_path,
        task_id="task_diag_001",
        subject="monitor:orders-service",
        request={
            "question": "订单服务报错 503",
            "log": "ERROR psycopg pool exhausted dsn=postgres://app: MySecretPass123@db:5432/orders\n",
        },
        diagnosis={
            "root_cause": "PostgreSQL 连接池耗尽，长事务未释放连接",
            "confidence": "high",
            "ci_evidence": [
                {
                    "line": 83,
                    "text": "psycopg.OperationalError: connection pool exhausted Authorization: Bearer sk-live- Leak9999",
                }
            ],
        },
    )
    assert draft is not None
    assert draft["state"] == "pending"
    # Unconfirmed draft must NOT create any ticket or memory yet!
    assert actions.list_tickets(db_path) == []
    assert long_term.recall(db_path, service="orders-service") == []

    captured_requests: list[dict] = []

    def _mock_github_api(request: httpx.Request) -> httpx.Response:
        captured_requests.append(
            {
                "method": request.method,
                "url": str(request.url),
                "auth": request.headers.get("authorization"),
                "version": request.headers.get("x-github-api-version"),
                "json": json.loads(request.content.decode("utf-8")),
            }
        )
        return httpx.Response(
            201,
            json={
                "number": 142,
                "html_url": "https://github.com/jefferyjfy/weiguan/issues/142",
            },
        )

    transport = httpx.MockTransport(_mock_github_api)
    approved = actions.approve_and_execute(
        db_path,
        draft["id"],
        "oncall-engineer",
        http_transport=transport,
    )
    assert approved is not None
    assert approved["state"] == "executed"
    assert approved["result"]["provider"] == "github"
    assert approved["result"]["issue_number"] == 142
    assert approved["result"]["issue_url"] == "https://github.com/jefferyjfy/weiguan/issues/142"
    assert "status" in approved["result"] and approved["result"]["status"] == "github_issue_created"

    # Verify the actual HTTP request sent to GitHub API!
    assert len(captured_requests) == 1
    sent = captured_requests[0]
    assert sent["method"] == "POST"
    assert sent["url"] == "https://api.github.com/repos/jefferyjfy/weiguan/issues"
    assert sent["auth"] == "Bearer ghp_testRealDispatchToken987654321"
    assert sent["version"] == "2022-11-28"
    assert "L83" in sent["json"]["body"]
    assert "Leak9999" not in sent["json"]["body"]
    assert "MySecretPass123" not in sent["json"]["body"]

    # Verify ticket row persisted in incident_tickets AND experience synced to long_term by error_signature!
    saved_tickets = actions.list_tickets(db_path, target="orders-service")
    assert len(saved_tickets) == 1
    assert saved_tickets[0]["issue_url"] == "https://github.com/jefferyjfy/weiguan/issues/142"

    matched_memories = long_term.recall_by_error_signature(
        db_path,
        "psycopg.OperationalError: connection pool exhausted",
        service="orders-service",
    )
    assert len(matched_memories) == 1
    assert "连接池耗尽" in matched_memories[0]["summary"]
    assert matched_memories[0]["confirmed_by"] == "oncall-engineer"


def test_hitl_local_ticket_persistence_when_no_github_token_and_probe_recovery(
    tmp_path: Path, monkeypatch
):
    """Without external GITHUB_TOKEN, ticket persists to incident_tickets; rerun_probe recovers incident."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_REPO", raising=False)

    db_path = tmp_path / "local_closed_loop.db"
    database.initialize_all_tables(db_path)

    # 1. Local DB ticket persistence (no fake static {"status": "draft_created"}!)
    draft = actions.propose(
        db_path,
        "create_ticket_draft",
        {
            "title": "Fix Redis maxmemory policy",
            "summary": "Session gateway hit OOM under noeviction",
            "evidence_lines": ["L62 OOM command not allowed"],
        },
        "人工确认本地落库工单",
        target="session-gw",
    )
    executed = actions.approve_and_execute(db_path, draft["id"], "operator-a")
    assert executed is not None and executed["state"] == "executed"
    assert executed["result"]["provider"] == "local_db"
    assert executed["result"]["status"] == "persisted_local"
    ticket_id = executed["result"]["ticket_id"]
    persisted = actions.get_ticket(db_path, ticket_id)
    assert persisted is not None
    assert persisted["title"] == "Fix Redis maxmemory policy"
    assert persisted["issue_url"] == f"local://incident_tickets/{ticket_id}"

    # 2. Open an incident in monitor_store, turn target healthy, approve rerun_probe -> auto recovers!
    monitor_store.record(
        db_path,
        "payment-gw",
        False,
        "HTTP 503 upstream unavailable",
        failures=1,
        recoveries=2,
        now=100.0,
    )
    snap_before = monitor_store.snapshot(db_path, targets=["payment-gw"])
    assert snap_before["incidents"][0]["recovered_at"] is None

    healthy_flag = Event()
    healthy_flag.set()

    class _HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if healthy_flag.is_set() else 503)
            self.end_headers()

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), _HealthHandler) as server:
        t = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        t.start()
        try:
            probe_url = f"http://127.0.0.1:{server.server_port}/healthz"
            probe_action = actions.propose(
                db_path,
                "rerun_probe",
                {"url": probe_url, "timeout": 2.0},
                "修复完成后申请立即重跑健康探针验证恢复",
                target="payment-gw",
            )
            probe_exec = actions.approve_and_execute(db_path, probe_action["id"], "operator-a", now=120.0)
        finally:
            server.shutdown()
            t.join()

    assert probe_exec is not None and probe_exec["state"] == "executed"
    assert probe_exec["result"]["healthy"] is True
    assert probe_exec["result"]["incident_recovered"] is True

    snap_after = monitor_store.snapshot(db_path, targets=["payment-gw"])
    assert snap_after["incidents"][0]["recovered_at"] == 120.0
    assert "HTTP 200" in snap_after["incidents"][0]["recovery_evidence"]
