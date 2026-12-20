"""Tests for SQLite WAL, PostgreSQL Outbox & outside-tx SKIP LOCKED queue, step checkpoints, and SSE Last-Event-ID."""
from __future__ import annotations

from contextlib import closing, contextmanager
import json
from pathlib import Path
from threading import Event, Thread
import time
from typing import Any

from fastapi.testclient import TestClient
import pytest

from guanwei.config import PROJECT_ROOT
from guanwei.interfaces import api
from guanwei.monitoring.config import MonitorConfig
from guanwei.monitoring.probes import extract_log_evidence_blocks
from guanwei.storage import database, task_store
from guanwei.storage.postgres_store import (
    CLAIM_TASK_SKIP_LOCKED_SQL,
    POSTGRES_SCHEMA_SQL,
    PostgresIdempotencyConflict,
    PostgresStore,
)
from guanwei.tasks import worker


def test_sqlite_wal_pragmas_and_initialize_all_tables(tmp_path: Path):
    """Verify SQLite explicit WAL, NORMAL synchronous, busy_timeout=5000, and full startup table creation."""
    db_path = tmp_path / "full_init.db"
    database.initialize_all_tables(db_path)

    with closing(database.connect(db_path)) as db:
        journal = db.execute("PRAGMA journal_mode").fetchone()[0].lower()
        sync_mode = db.execute("PRAGMA synchronous").fetchone()[0]
        busy_ms = db.execute("PRAGMA busy_timeout").fetchone()[0]
        tables = {
            r[0]
            for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'").fetchall()
        }

    assert journal == "wal"
    assert sync_mode == 1  # NORMAL = 1 in SQLite
    assert busy_ms == 5000
    assert {
        "tasks",
        "task_requests",
        "task_owners",
        "task_checkpoints",
        "task_events",
        "monitor_targets",
        "monitor_incidents",
        "monitor_events",
        "pending_actions",
        "incident_tickets",
        "agent_memories",
        "security_audit",
    } <= tables


class _FakePgState:
    """In-memory transactional harness verifying PostgresStore SQL contracts & tx boundaries."""

    def __init__(self) -> None:
        self.active_transactions = 0
        self.committed_transactions = 0
        self.rolled_back_transactions = 0
        self.executed_sql: list[str] = []
        self.targets: dict[str, dict[str, Any]] = {}
        self.incidents: list[dict[str, Any]] = []
        self.outbox: list[dict[str, Any]] = []
        self.tasks: dict[str, dict[str, Any]] = {}
        self.task_requests: dict[str, tuple[str, bytes]] = {}
        self.checkpoints: dict[str, list[dict[str, Any]]] = {}
        self.events: list[dict[str, Any]] = []
        self.fail_on_outbox = False

    def snapshot(self):
        return json.loads(
            json.dumps(
                {
                    "targets": self.targets,
                    "incidents": self.incidents,
                    "outbox": self.outbox,
                    "tasks": self.tasks,
                    "checkpoints": self.checkpoints,
                    "events": self.events,
                },
                default=list,
            )
        )


class _FakePgCursor:
    def __init__(self, state: _FakePgState) -> None:
        self.s = state
        self._rows: list[Any] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        norm = " ".join(sql.split())
        self.s.executed_sql.append(norm)
        self._rows = []

        if "INSERT INTO task_events" in norm:
            task_id, ev_type, step_name, data_json, ts = params
            ev_id = len(self.s.events) + 1
            self.s.events.append(
                {
                    "id": ev_id,
                    "task_id": task_id,
                    "event_type": ev_type,
                    "step_name": step_name,
                    "data_json": data_json,
                    "created_at": ts,
                }
            )
            self._rows = [{"id": ev_id}]
        elif "INSERT INTO tasks" in norm:
            task_id, messages_json, preview, ts, updated = params
            self.s.tasks[task_id] = {
                "id": task_id,
                "state": "queued",
                "messages": json.loads(messages_json),
                "preview": preview,
                "worker": None,
                "result": None,
                "created_at": ts,
                "updated_at": updated,
            }
        elif "SELECT task_id, request_hash FROM task_requests" in norm:
            key = params[0]
            if key in self.s.task_requests:
                tid, rhash = self.s.task_requests[key]
                self._rows = [{"task_id": tid, "request_hash": rhash}]
        elif "INSERT INTO task_requests" in norm:
            key, tid, rhash = params
            self.s.task_requests[key] = (tid, bytes(rhash))
        elif "INSERT INTO monitor_targets" in norm:
            target, healthy, evidence, ts, c_fail, c_ok = params
            prev = self.s.targets.get(target)
            if prev is None:
                entry = {
                    "target": target,
                    "healthy": healthy,
                    "evidence": evidence,
                    "checked_at": ts,
                    "consecutive_failures": c_fail,
                    "consecutive_successes": c_ok,
                }
                self.s.targets[target] = entry
            else:
                entry = prev
                entry["healthy"] = healthy
                entry["evidence"] = evidence
                entry["checked_at"] = ts
                entry["consecutive_failures"] = 0 if healthy else entry["consecutive_failures"] + 1
                entry["consecutive_successes"] = entry["consecutive_successes"] + 1 if healthy else 0
            self._rows = [
                {
                    "consecutive_failures": entry["consecutive_failures"],
                    "consecutive_successes": entry["consecutive_successes"],
                }
            ]
        elif "FROM monitor_incidents AS i" in norm and "recovered_at IS NULL" in norm:
            target = params[0]
            for inc in self.s.incidents:
                if inc["target"] == target and inc["recovered_at"] is None:
                    self._rows = [{"id": inc["id"], "notification_channel": "feishu"}]
                    break
        elif "INSERT INTO monitor_incidents" in norm:
            target, ts, evidence, task_id = params
            # Enforce partial unique index monitor_one_open_incident!
            if any(i["target"] == target and i["recovered_at"] is None for i in self.s.incidents):
                raise RuntimeError("duplicate key value violates unique constraint monitor_one_open_incident")
            inc_id = len(self.s.incidents) + 1
            self.s.incidents.append(
                {
                    "id": inc_id,
                    "target": target,
                    "opened_at": ts,
                    "evidence": evidence,
                    "recovered_at": None,
                    "diagnosis_task_id": task_id,
                }
            )
            self._rows = [{"id": inc_id}]
        elif "INSERT INTO monitor_events" in norm:
            if self.s.fail_on_outbox:
                raise RuntimeError("simulated outbox write error")
            target, inc_id, kind, channel, evidence, ts, next_at = params
            ev_id = len(self.s.outbox) + 1
            self.s.outbox.append(
                {
                    "id": ev_id,
                    "target": target,
                    "incident_id": inc_id,
                    "kind": kind,
                    "notification_channel": channel,
                    "evidence": evidence,
                    "created_at": ts,
                    "next_attempt_at": next_at,
                }
            )
            self._rows = [{"id": ev_id}]
        elif "FOR UPDATE SKIP LOCKED" in norm and "UPDATE tasks AS t" in norm:
            worker_name, ts = params
            queued = sorted(
                (t for t in self.s.tasks.values() if t["state"] == "queued"),
                key=lambda x: (x["created_at"], x["id"]),
            )
            if queued:
                picked = queued[0]
                picked["state"] = "running"
                picked["worker"] = worker_name
                picked["updated_at"] = ts
                self._rows = [
                    {"id": picked["id"], "messages": picked["messages"], "preview": picked["preview"]}
                ]
        elif "SELECT COALESCE(MAX(step_index), -1) + 1" in norm:
            tid = params[0]
            existing = self.s.checkpoints.get(tid, [])
            next_idx = (max(c["step_index"] for c in existing) + 1) if existing else 0
            self._rows = [{"next_idx": next_idx}]
        elif "INSERT INTO task_checkpoints" in norm:
            tid, idx, step_name, payload_json, ts = params
            bucket = self.s.checkpoints.setdefault(tid, [])
            for item in bucket:
                if item["step_name"] == step_name:
                    item["payload_json"] = json.loads(payload_json)
                    item["created_at"] = ts
                    self._rows = [{"step_index": item["step_index"]}]
                    return
            bucket.append(
                {
                    "step_index": idx,
                    "step_name": step_name,
                    "payload_json": json.loads(payload_json),
                    "created_at": ts,
                }
            )
            self._rows = [{"step_index": idx}]
        elif "SELECT step_name, payload_json FROM task_checkpoints" in norm:
            tid = params[0]
            bucket = sorted(self.s.checkpoints.get(tid, []), key=lambda c: c["step_index"])
            self._rows = [{"step_name": c["step_name"], "payload_json": c["payload_json"]} for c in bucket]
        elif "UPDATE tasks SET state = %s, result = %s::jsonb" in norm:
            st, res_json, ts, tid = params
            self.s.tasks[tid]["state"] = st
            self.s.tasks[tid]["result"] = json.loads(res_json)
            self.s.tasks[tid]["updated_at"] = ts
        elif "SELECT id FROM tasks WHERE state = 'running' FOR UPDATE" in norm:
            self._rows = [{"id": t["id"]} for t in self.s.tasks.values() if t["state"] == "running"]
        elif "SELECT step_name FROM task_checkpoints" in norm:
            tid = params[0]
            bucket = sorted(self.s.checkpoints.get(tid, []), key=lambda c: c["step_index"])
            self._rows = [{"step_name": c["step_name"]} for c in bucket]
        elif "UPDATE tasks SET state = 'queued', worker = NULL" in norm:
            ts, tid = params
            self.s.tasks[tid]["state"] = "queued"
            self.s.tasks[tid]["worker"] = None
            self.s.tasks[tid]["updated_at"] = ts
        elif "SELECT state, worker, result FROM tasks" in norm:
            tid = params[0]
            if tid in self.s.tasks:
                t = self.s.tasks[tid]
                self._rows = [{"state": t["state"], "worker": t["worker"], "result": t["result"]}]
        elif "FROM task_events WHERE task_id = %s AND id > %s" in norm:
            tid, after_id = params
            self._rows = [
                e for e in self.s.events if e["task_id"] == tid and e["id"] > after_id
            ]

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakePgConn:
    def __init__(self, state: _FakePgState) -> None:
        self.s = state

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    @contextmanager
    def transaction(self):
        snap = self.s.snapshot()
        self.s.active_transactions += 1
        try:
            yield
        except Exception:
            self.s.targets = snap["targets"]
            self.s.incidents = snap["incidents"]
            self.s.outbox = snap["outbox"]
            self.s.tasks = snap["tasks"]
            self.s.checkpoints = snap["checkpoints"]
            self.s.events = snap["events"]
            self.s.rolled_back_transactions += 1
            raise
        finally:
            self.s.active_transactions -= 1
        self.s.committed_transactions += 1

    def cursor(self):
        return _FakePgCursor(self.s)


def test_postgres_outbox_atomicity_skip_locked_and_outside_tx_llm_execution():
    """Verify PostgreSQL DDL, atomic Outbox rollback, SKIP LOCKED claim, and zero open DB tx during LLM calls."""
    assert "CREATE UNIQUE INDEX IF NOT EXISTS monitor_one_open_incident" in POSTGRES_SCHEMA_SQL
    assert "FOR UPDATE SKIP LOCKED" in CLAIM_TASK_SKIP_LOCKED_SQL

    pg_state = _FakePgState()
    store = PostgresStore("postgresql://guanwei:pass@localhost:5432/guanwei", conn_factory=lambda: _FakePgConn(pg_state))
    store.initialize_all_tables()

    # 1. Outbox write failure must roll back incident AND diagnostic task atomically!
    pg_state.fail_on_outbox = True
    with pytest.raises(RuntimeError, match="simulated outbox write error"):
        store.record_incident_with_outbox(
            "orders-api", False, "HTTP 503 pool exhausted", failures=1, recoveries=1, live_diagnosis=True
        )
    assert pg_state.incidents == []
    assert pg_state.tasks == {}
    assert pg_state.rolled_back_transactions == 1

    # 2. Healthy outbox commit writes incident + queued task + feishu outbox event in ONE transaction.
    pg_state.fail_on_outbox = False
    tx_before = pg_state.committed_transactions
    outcome = store.record_incident_with_outbox(
        "orders-api", False, "HTTP 503 pool exhausted", failures=1, recoveries=1, live_diagnosis=True, now=100.0
    )
    assert pg_state.committed_transactions == tx_before + 1
    assert len(pg_state.incidents) == 1
    assert len(pg_state.outbox) == 1 and pg_state.outbox[0]["notification_channel"] == "feishu"
    diag_task_id = outcome["diagnosis_task_id"]
    assert diag_task_id in pg_state.tasks

    # Idempotency conflict check on enqueue_task.
    t_idem = store.enqueue_task("q1", "log1", False, idempotency_key="pg-k1", now=101.0)
    assert store.enqueue_task("q1", "log1", False, idempotency_key="pg-k1", now=101.5) == t_idem
    with pytest.raises(PostgresIdempotencyConflict):
        store.enqueue_task("q_different", "log1", False, idempotency_key="pg-k1", now=102.0)

    # 3. Slow LLM execution runs strictly OUTSIDE any DB transaction (active_transactions == 0).
    tx_observed_during_llm: list[int] = []

    def _crashing_llm_runner(*, task_id, payload, preview, on_step, completed_steps):
        tx_observed_during_llm.append(pg_state.active_transactions)
        on_step("denoise_and_route", {"kept_lines": 18})
        tx_observed_during_llm.append(pg_state.active_transactions)
        on_step("log_analysis_agent", {"primary_line": 83})
        raise RuntimeError("simulated container restart mid-diagnosis")

    # Simulate crash while task is running (claim + save 2 checkpoints, before finish):
    claimed = store.claim_next_task("worker-pg-1")
    assert claimed is not None and claimed[0] == diag_task_id
    assert pg_state.active_transactions == 0
    store.save_step_checkpoint(diag_task_id, "denoise_and_route", {"kept_lines": 18})
    store.save_step_checkpoint(diag_task_id, "log_analysis_agent", {"primary_line": 83})

    # Startup recovery sees saved checkpoints and requeues the interrupted task instead of losing progress!
    recovery = store.recover_interrupted_tasks()
    assert recovery == {"resumed": [diag_task_id], "failed": []}
    assert pg_state.tasks[diag_task_id]["state"] == "queued"

    # Worker claims resumed task and finishes remaining step outside DB transaction.
    executed_steps_on_resume: list[str] = []

    def _resumed_llm_runner(*, task_id, payload, preview, on_step, completed_steps):
        tx_observed_during_llm.append(pg_state.active_transactions)
        assert list(completed_steps.keys()) == ["denoise_and_route", "log_analysis_agent"]
        if "supervisor_summarize" not in completed_steps:
            executed_steps_on_resume.append("supervisor_summarize")
            on_step("supervisor_summarize", {"root_cause": "connection pool exhausted"})
        return {"answer": "PostgreSQL connection pool exhausted at L83"}

    res = store.execute_task_outside_transaction("worker-pg-2", _resumed_llm_runner)
    assert res is not None and res["state"] == "done"
    assert res["result"]["resumed_from_steps"] == ["denoise_and_route", "log_analysis_agent"]
    assert executed_steps_on_resume == ["supervisor_summarize"]
    assert all(active == 0 for active in tx_observed_during_llm)
    assert len(store.list_task_events(diag_task_id, after_id=0)) >= 5


def test_worker_on_step_checkpoint_resume_and_sse_last_event_id_reconnection(tmp_path: Path, monkeypatch):
    """Verify worker.py on_step checkpoints, crash recovery resume, and SSE Last-Event-ID delta replay."""
    db_path = tmp_path / "sse_resume.db"
    database.initialize_all_tables(db_path)
    monkeypatch.setattr(api, "DB", db_path)

    task_id = task_store.enqueue("为什么构建失败？", "STEP Test\nERROR assertion failed at L2\n", False, db_path, ci=True)

    # Simulate worker claiming task, saving 2 step checkpoints, and server restarting before completion.
    with closing(database.connect(db_path)) as db:
        claimed_id, _, _ = task_store.claim(db, "worker-before-crash")
    assert claimed_id == task_id

    cp1 = task_store.save_checkpoint(db_path, task_id, "denoise_and_route", {"filtered_ratio": 0.99})
    cp2 = task_store.save_checkpoint(db_path, task_id, "git_diff_agent", {"changed_files": ["src/order.py"]})

    # Startup recovery requeues checkpointed task while preserving checkpoints.
    recovered = task_store.recover_interrupted(db_path)
    assert recovered["resumed"] == [task_id]
    assert task_store.lookup(task_id, db_path)["state"] == "queued"

    # Now run real worker.work with an orchestrator stub that accepts on_step & resume_checkpoints.
    seen_resume: list[list[str]] = []

    def _orchestrator_with_on_step(client, model, question, log, *, ci=False, on_step=None, resume_checkpoints=None, **kw):
        seen_resume.append(list((resume_checkpoints or {}).keys()))
        if on_step is not None:
            on_step("supervisor_summarize", {"root_cause": "Assertion failure in src/order.py"})
        return {"answer": "根因已定位：L2 断言失败", "confidence": "high"}

    from contextlib import nullcontext
    monkeypatch.setattr(worker, "create_client", lambda: nullcontext(object()))
    monkeypatch.setattr(worker, "run_agent", _orchestrator_with_on_step)

    stop = Event()
    t = Thread(target=worker.work, args=("worker-after-restart", stop, db_path))
    t.start()
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if task_store.lookup(task_id, db_path)["state"] == "done":
                break
            time.sleep(0.05)
    finally:
        stop.set()
        t.join(timeout=3)

    final_task = task_store.lookup(task_id, db_path)
    assert final_task["state"] == "done"
    assert seen_resume == [["denoise_and_route", "git_diff_agent"]]
    assert final_task["result"]["resumed_from_steps"] == ["denoise_and_route", "git_diff_agent"]

    # Verify SSE endpoint full replay vs Last-Event-ID reconnection delta replay!
    monkeypatch.setattr(api.app.state, "access_policy", api.load_access(), raising=False)
    with closing(TestClient(api.app)) as client:
        full_sse = client.get(f"/tasks/{task_id}/events")
        assert full_sse.status_code == 200
        full_ids = [
            int(line.removeprefix("id: ").strip())
            for line in full_sse.text.splitlines()
            if line.startswith("id: ")
        ]
        assert len(full_ids) >= 5
        assert cp1["event_id"] in full_ids and cp2["event_id"] in full_ids

        # Reconnect sending Last-Event-ID = cp2["event_id"]: must ONLY receive events strictly after cp2!
        resumed_sse = client.get(
            f"/tasks/{task_id}/events",
            headers={"Last-Event-ID": str(cp2["event_id"])},
        )
        assert resumed_sse.status_code == 200
        resumed_ids = [
            int(line.removeprefix("id: ").strip())
            for line in resumed_sse.text.splitlines()
            if line.startswith("id: ")
        ]
        assert resumed_ids
        assert all(eid > cp2["event_id"] for eid in resumed_ids)
        assert "supervisor_summarize" in resumed_sse.text
        assert '"state": "done"' in resumed_sse.text


def test_monitor_template_and_probe_time_window_multiline_stacktrace():
    """Verify examples/monitor.json is a clean external template and probes extract multi-line stacktraces in time window."""
    monitor_example = PROJECT_ROOT / "examples" / "monitor.json"
    raw = monitor_example.read_text(encoding="utf-8")
    assert "/openapi.json" not in raw
    cfg = MonitorConfig.model_validate_json(raw)
    assert len(cfg.targets) >= 2
    assert all("127.0.0.1:8000" not in t.url and "127.0.0.1:8010" not in t.url for t in cfg.targets)

    sample_log = "\n".join(
        [
            "2026-12-20T10:00:00Z ERROR [old] stale timeout from two hours ago",
            "2026-12-20T11:58:10Z INFO [http] GET /healthz 200",
            "2026-12-20T11:59:30Z Traceback (most recent call last):",
            '  File "/app/orders/repo.py", line 112, in fetch_order',
            "    conn = pool.getconn(key='Bearer sk-live-secretShouldBeRedacted12345')",
            "psycopg.PoolTimeout: connection pool exhausted after 3.0s",
            "2026-12-20T11:59:45Z INFO [http] request finished",
        ]
    )
    blocks = extract_log_evidence_blocks(sample_log, window_seconds=300)
    assert len(blocks) == 1
    assert "Traceback (most recent call last):" in blocks[0]
    assert 'File "/app/orders/repo.py", line 112' in blocks[0]
    assert "psycopg.PoolTimeout: connection pool exhausted" in blocks[0]
    assert "stale timeout" not in blocks[0]
    assert "sk-live-secretShouldBeRedacted12345" not in blocks[0]


def test_worker_source_router_three_way_integration(tmp_path: Path):
    """Verify worker.build_source_router bridges live DB status, local Git workspace, and hybrid runbooks."""
    db_path = tmp_path / "router_bridge.db"
    database.initialize_all_tables(db_path)
    tid = task_store.enqueue("检查健康", "ERROR 503", True, db_path)

    router = worker.build_source_router(db_path, repo_path=PROJECT_ROOT)

    rt = router.retrieve(f"查询当前活跃故障与排队任务状态 task_id={tid}")
    assert rt["source"] == "postgresql"
    assert tid in rt["data"]["tasks"]

    git_res = router.retrieve("查看最近提交的 git diff 代码变更")
    assert git_res["source"] == "git"
    assert isinstance(git_res["data"], dict)

    kb_res = router.retrieve("PostgreSQL 连接池耗尽排障手册怎么处理？")
    assert kb_res["source"] == "milvus_hybrid"
    assert "runbooks" in kb_res["data"]
