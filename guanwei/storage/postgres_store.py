"""Production PostgreSQL storage engine using psycopg v3.

Implements:
1. Partial unique index preventing duplicate active incidents + Transactional Outbox
   atomically writing incident, diagnostic task, and pending Feishu alert in one transaction.
2. Row-level locking async task queue using ``SELECT ... FOR UPDATE SKIP LOCKED``.
3. Strict outside-transaction LLM execution with per-step checkpoints (``task_checkpoints``)
   and ordered SSE stream events (``task_events``), supporting crash/restart breakpoint resume
   and ``Last-Event-ID`` SSE reconnection replay.
"""
from __future__ import annotations

from hashlib import sha256
import json
from time import time
from typing import Any, Callable
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row

from guanwei.config import get_database_url
from guanwei.security.redaction import redact, redact_data


class PostgresIdempotencyConflict(ValueError):
    """Raised when an Idempotency-Key is reused with different task inputs."""


POSTGRES_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    state TEXT NOT NULL CHECK (state IN ('queued', 'running', 'done', 'failed')),
    messages JSONB NOT NULL,
    preview BOOLEAN NOT NULL DEFAULT FALSE,
    worker TEXT,
    result JSONB,
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS tasks_queued_skip_locked_idx
    ON tasks (created_at ASC, id ASC)
    WHERE state = 'queued';

CREATE TABLE IF NOT EXISTS task_requests (
    request_key TEXT PRIMARY KEY NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    request_hash BYTEA NOT NULL
);

CREATE TABLE IF NOT EXISTS task_owners (
    task_id TEXT PRIMARY KEY NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    subject TEXT NOT NULL,
    request_key TEXT,
    request_hash BYTEA,
    CHECK ((request_key IS NULL) = (request_hash IS NULL)),
    UNIQUE (subject, request_key)
);

CREATE TABLE IF NOT EXISTS task_checkpoints (
    id BIGSERIAL PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    step_index INTEGER NOT NULL,
    step_name TEXT NOT NULL,
    payload_json JSONB NOT NULL,
    created_at DOUBLE PRECISION NOT NULL,
    UNIQUE (task_id, step_name)
);

CREATE INDEX IF NOT EXISTS idx_pg_task_checkpoints_order
    ON task_checkpoints (task_id, step_index ASC, id ASC);

CREATE TABLE IF NOT EXISTS task_events (
    id BIGSERIAL PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    event_type TEXT NOT NULL,
    step_name TEXT,
    data_json JSONB NOT NULL,
    created_at DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_pg_task_events_stream
    ON task_events (task_id, id ASC);

CREATE TABLE IF NOT EXISTS monitor_targets (
    target TEXT PRIMARY KEY NOT NULL,
    healthy BOOLEAN NOT NULL,
    evidence TEXT NOT NULL,
    checked_at DOUBLE PRECISION NOT NULL,
    consecutive_failures INTEGER NOT NULL,
    consecutive_successes INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS monitor_incidents (
    id BIGSERIAL PRIMARY KEY,
    target TEXT NOT NULL REFERENCES monitor_targets(target),
    opened_at DOUBLE PRECISION NOT NULL,
    evidence TEXT NOT NULL,
    recovered_at DOUBLE PRECISION,
    recovery_evidence TEXT,
    diagnosis_task_id TEXT REFERENCES tasks(id),
    acknowledged_by TEXT,
    acknowledged_at DOUBLE PRECISION
);

CREATE UNIQUE INDEX IF NOT EXISTS monitor_one_open_incident
    ON monitor_incidents (target)
    WHERE recovered_at IS NULL;

CREATE INDEX IF NOT EXISTS monitor_diagnosis_task_idx
    ON monitor_incidents (diagnosis_task_id)
    WHERE diagnosis_task_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS monitor_events (
    id BIGSERIAL PRIMARY KEY,
    target TEXT NOT NULL REFERENCES monitor_targets(target),
    incident_id BIGINT NOT NULL REFERENCES monitor_incidents(id),
    kind TEXT NOT NULL CHECK (kind IN ('opened', 'recovered', 'reminder')),
    notification_channel TEXT NOT NULL CHECK (notification_channel IN ('log', 'feishu')),
    evidence TEXT NOT NULL,
    created_at DOUBLE PRECISION NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at DOUBLE PRECISION NOT NULL,
    delivered_at DOUBLE PRECISION,
    cancelled_at DOUBLE PRECISION,
    UNIQUE (incident_id, kind)
);

CREATE INDEX IF NOT EXISTS monitor_pending_outbox_idx
    ON monitor_events (next_attempt_at ASC, id ASC)
    WHERE delivered_at IS NULL AND cancelled_at IS NULL;

CREATE TABLE IF NOT EXISTS pending_actions (
    id TEXT PRIMARY KEY,
    task_id TEXT,
    target TEXT,
    action_type TEXT NOT NULL,
    params_json JSONB NOT NULL,
    reason TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending', 'approved', 'rejected', 'executed', 'failed')),
    proposed_by TEXT NOT NULL,
    created_at DOUBLE PRECISION NOT NULL,
    decided_by TEXT,
    decided_at DOUBLE PRECISION,
    result_json JSONB
);

CREATE TABLE IF NOT EXISTS incident_tickets (
    id TEXT PRIMARY KEY,
    action_id TEXT UNIQUE,
    task_id TEXT,
    target TEXT,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    provider TEXT NOT NULL,
    issue_number INTEGER,
    issue_url TEXT,
    status TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_at DOUBLE PRECISION NOT NULL
);

CREATE TABLE IF NOT EXISTS agent_memories (
    id BIGSERIAL PRIMARY KEY,
    scope TEXT NOT NULL CHECK (scope IN ('service', 'actor')),
    scope_key TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('confirmed_root_cause', 'operator_preference')),
    error_signature TEXT,
    summary TEXT NOT NULL,
    source_id TEXT,
    confirmed_by TEXT NOT NULL,
    created_at DOUBLE PRECISION NOT NULL
);

CREATE TABLE IF NOT EXISTS security_audit (
    id BIGSERIAL PRIMARY KEY,
    occurred_at DOUBLE PRECISION NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    resource TEXT NOT NULL
);
"""

CLAIM_TASK_SKIP_LOCKED_SQL = """
WITH next_task AS (
    SELECT id
    FROM tasks
    WHERE state = 'queued'
    ORDER BY created_at ASC, id ASC
    LIMIT 1
    FOR UPDATE SKIP LOCKED
)
UPDATE tasks AS t
SET state = 'running',
    worker = %s,
    updated_at = %s
FROM next_task
WHERE t.id = next_task.id
RETURNING t.id, t.messages, t.preview
"""

CLAIM_OUTBOX_SKIP_LOCKED_SQL = """
WITH due_events AS (
    SELECT e.id
    FROM monitor_events AS e
    WHERE e.delivered_at IS NULL
      AND e.cancelled_at IS NULL
      AND e.next_attempt_at <= %s
      AND (%s OR e.notification_channel = 'log')
      AND NOT EXISTS (
          SELECT 1 FROM monitor_events AS older
          WHERE older.target = e.target
            AND older.notification_channel = e.notification_channel
            AND older.id < e.id
            AND older.delivered_at IS NULL
            AND older.cancelled_at IS NULL
      )
    ORDER BY e.next_attempt_at ASC, e.id ASC
    LIMIT %s
    FOR UPDATE SKIP LOCKED
)
SELECT m.*
FROM monitor_events AS m
JOIN due_events AS d ON d.id = m.id
ORDER BY m.next_attempt_at ASC, m.id ASC
"""


def _canonical_messages(question: str, log: str, ci: bool, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"question": question, "log": log}
    if ci:
        payload["ci"] = True
    if extra:
        for k, v in extra.items():
            if v is not None and k not in payload:
                payload[k] = v
    return payload


class PostgresStore:
    """PostgreSQL transactional store and outside-transaction checkpoint task queue."""

    def __init__(
        self,
        dsn: str | None = None,
        *,
        conn_factory: Callable[[], Any] | None = None,
    ) -> None:
        resolved = (dsn or get_database_url() or "").strip()
        if not resolved and conn_factory is None:
            raise ValueError("PostgreSQL DATABASE_URL (postgresql://...) or conn_factory is required")
        self.dsn = resolved
        self._conn_factory = conn_factory

    def connect(self):
        if self._conn_factory is not None:
            return self._conn_factory()
        return psycopg.connect(self.dsn, autocommit=False, row_factory=dict_row)

    def initialize_all_tables(self) -> None:
        with self.connect() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(POSTGRES_SCHEMA_SQL)

    def _insert_event_in_tx(
        self,
        cur,
        task_id: str,
        event_type: str,
        data: dict[str, Any],
        *,
        step_name: str | None = None,
        now: float | None = None,
    ) -> int:
        ts = time() if now is None else float(now)
        cur.execute(
            """INSERT INTO task_events (task_id, event_type, step_name, data_json, created_at)
               VALUES (%s, %s, %s, %s::jsonb, %s)
               RETURNING id""",
            (task_id, event_type, step_name, json.dumps(redact_data(data), ensure_ascii=False), ts),
        )
        row = cur.fetchone()
        return int(row["id"] if isinstance(row, dict) else row[0])

    def _insert_task_in_tx(
        self,
        cur,
        question: str,
        log: str,
        preview: bool,
        *,
        ci: bool = False,
        extra: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> str:
        ts = time() if now is None else float(now)
        task_id = uuid4().hex
        redacted_payload = _canonical_messages(redact(question), redact(log), ci, redact_data(extra or {}))
        cur.execute(
            """INSERT INTO tasks (id, state, messages, preview, created_at, updated_at)
               VALUES (%s, 'queued', %s::jsonb, %s, %s, %s)""",
            (task_id, json.dumps(redacted_payload, ensure_ascii=False), bool(preview), ts, ts),
        )
        self._insert_event_in_tx(
            cur,
            task_id,
            "queued",
            {"state": "queued", "task_id": task_id, "preview": bool(preview)},
            now=ts,
        )
        return task_id

    def enqueue_task(
        self,
        question: str,
        log: str,
        preview: bool = False,
        *,
        ci: bool = False,
        idempotency_key: str | None = None,
        subject: str | None = None,
        extra: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> str:
        if subject is not None and (
            not subject.strip() or subject == "local" or subject.startswith(("monitor:", "system:"))
        ):
            raise ValueError("Invalid task owner")

        ts = time() if now is None else float(now)
        request_hash: bytes | None = None
        if idempotency_key is not None:
            digest = sha256(b"1" if preview else b"0")
            raw_ser = json.dumps(
                _canonical_messages(question, log, ci),
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=True,
            )
            digest.update(raw_ser.encode("ascii"))
            request_hash = digest.digest()

        with self.connect() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    if idempotency_key is not None:
                        if subject is None:
                            cur.execute(
                                "SELECT task_id, request_hash FROM task_requests WHERE request_key = %s FOR UPDATE",
                                (idempotency_key,),
                            )
                        else:
                            cur.execute(
                                """SELECT task_id, request_hash FROM task_owners
                                   WHERE subject = %s AND request_key = %s FOR UPDATE""",
                                (subject, idempotency_key),
                            )
                        prior = cur.fetchone()
                        if prior is not None:
                            prior_id = prior["task_id"] if isinstance(prior, dict) else prior[0]
                            prior_hash = bytes(prior["request_hash"] if isinstance(prior, dict) else prior[1])
                            if prior_hash != request_hash:
                                raise PostgresIdempotencyConflict(
                                    "Idempotency-Key already used with different task inputs"
                                )
                            return str(prior_id)

                    task_id = self._insert_task_in_tx(
                        cur, question, log, preview, ci=ci, extra=extra, now=ts
                    )
                    if subject is not None:
                        cur.execute(
                            """INSERT INTO task_owners (task_id, subject, request_key, request_hash)
                               VALUES (%s, %s, %s, %s)""",
                            (task_id, subject, idempotency_key, request_hash),
                        )
                    elif idempotency_key is not None:
                        cur.execute(
                            """INSERT INTO task_requests (request_key, task_id, request_hash)
                               VALUES (%s, %s, %s)""",
                            (idempotency_key, task_id, request_hash),
                        )
                    cur.execute(
                        """INSERT INTO security_audit (occurred_at, actor, action, resource)
                           VALUES (%s, %s, 'task.submit', %s)""",
                        (ts, subject or "local", task_id),
                    )
        return task_id

    def record_incident_with_outbox(
        self,
        target: str,
        healthy: bool,
        evidence: str,
        *,
        failures: int = 3,
        recoveries: int = 2,
        now: float | None = None,
        live_diagnosis: bool = True,
        notification_channel: str = "feishu",
    ) -> dict[str, Any] | None:
        """Atomically persist target state, open/recover incident, diagnostic task, and Feishu outbox event."""
        if min(failures, recoveries) < 1:
            raise ValueError("Incident thresholds must be positive")
        if notification_channel not in {"log", "feishu"}:
            raise ValueError("Unknown notification channel")

        ts = time() if now is None else float(now)
        safe_evidence = redact(evidence)

        with self.connect() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        """INSERT INTO monitor_targets (
                               target, healthy, evidence, checked_at, consecutive_failures, consecutive_successes
                           ) VALUES (%s, %s, %s, %s, %s, %s)
                           ON CONFLICT (target) DO UPDATE SET
                               healthy = EXCLUDED.healthy,
                               evidence = EXCLUDED.evidence,
                               checked_at = EXCLUDED.checked_at,
                               consecutive_failures = CASE
                                   WHEN EXCLUDED.healthy THEN 0
                                   ELSE monitor_targets.consecutive_failures + 1
                               END,
                               consecutive_successes = CASE
                                   WHEN EXCLUDED.healthy THEN monitor_targets.consecutive_successes + 1
                                   ELSE 0
                               END
                           WHERE EXCLUDED.checked_at >= monitor_targets.checked_at
                           RETURNING consecutive_failures, consecutive_successes""",
                        (target, bool(healthy), safe_evidence, ts, int(not healthy), int(healthy)),
                    )
                    counts = cur.fetchone()
                    if counts is None:
                        return None
                    consec_fail = int(counts["consecutive_failures"] if isinstance(counts, dict) else counts[0])
                    consec_ok = int(counts["consecutive_successes"] if isinstance(counts, dict) else counts[1])

                    cur.execute(
                        """SELECT i.id, e.notification_channel
                           FROM monitor_incidents AS i
                           JOIN monitor_events AS e ON e.incident_id = i.id AND e.kind = 'opened'
                           WHERE i.target = %s AND i.recovered_at IS NULL
                           FOR UPDATE OF i""",
                        (target,),
                    )
                    open_inc = cur.fetchone()

                    if open_inc is None and consec_fail >= failures:
                        task_id = None
                        if live_diagnosis:
                            summary = safe_evidence.partition("\n")[0][:240]
                            question = (
                                f"分析监控目标 {target} 的故障。探测摘要为“{summary}”。"
                                "结合日志堆栈、最近代码变更与排障手册定位根因并给出修复建议。"
                            )
                            task_id = self._insert_task_in_tx(cur, question, safe_evidence, False, now=ts)

                        cur.execute(
                            """INSERT INTO monitor_incidents (target, opened_at, evidence, diagnosis_task_id)
                               VALUES (%s, %s, %s, %s)
                               RETURNING id""",
                            (target, ts, safe_evidence, task_id),
                        )
                        inc_row = cur.fetchone()
                        incident_id = int(inc_row["id"] if isinstance(inc_row, dict) else inc_row[0])
                        kind = "opened"
                        channel = notification_channel
                    elif open_inc is not None and consec_ok >= recoveries:
                        incident_id = int(open_inc["id"] if isinstance(open_inc, dict) else open_inc[0])
                        channel = str(
                            open_inc["notification_channel"] if isinstance(open_inc, dict) else open_inc[1]
                        )
                        cur.execute(
                            """UPDATE monitor_incidents
                               SET recovered_at = %s, recovery_evidence = %s
                               WHERE id = %s""",
                            (ts, safe_evidence, incident_id),
                        )
                        cur.execute(
                            """UPDATE monitor_events
                               SET cancelled_at = %s
                               WHERE incident_id = %s AND kind = 'reminder'
                                 AND delivered_at IS NULL AND cancelled_at IS NULL""",
                            (ts, incident_id),
                        )
                        task_id = None
                        kind = "recovered"
                    else:
                        return None

                    cur.execute(
                        """INSERT INTO monitor_events (
                               target, incident_id, kind, notification_channel,
                               evidence, created_at, next_attempt_at
                           ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                           RETURNING id""",
                        (target, incident_id, kind, channel, safe_evidence, ts, ts),
                    )
                    ev_row = cur.fetchone()
                    outbox_event_id = int(ev_row["id"] if isinstance(ev_row, dict) else ev_row[0])

        return {
            "incident_id": incident_id,
            "kind": kind,
            "diagnosis_task_id": task_id,
            "outbox_event_id": outbox_event_id,
            "notification_channel": channel,
        }

    def claim_next_task(self, worker_name: str, *, now: float | None = None) -> tuple[str, dict[str, Any], bool] | None:
        """Atomically claim one queued task via FOR UPDATE SKIP LOCKED and immediately close transaction."""
        ts = time() if now is None else float(now)
        with self.connect() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(CLAIM_TASK_SKIP_LOCKED_SQL, (worker_name, ts))
                    row = cur.fetchone()
                    if row is None:
                        return None
                    task_id = str(row["id"] if isinstance(row, dict) else row[0])
                    raw_messages = row["messages"] if isinstance(row, dict) else row[1]
                    preview = bool(row["preview"] if isinstance(row, dict) else row[2])
                    if isinstance(raw_messages, str):
                        messages = redact_data(json.loads(raw_messages))
                    else:
                        messages = redact_data(raw_messages)
                    self._insert_event_in_tx(
                        cur,
                        task_id,
                        "running",
                        {"state": "running", "worker": worker_name},
                        now=ts,
                    )
        return task_id, messages, preview

    def save_step_checkpoint(
        self,
        task_id: str,
        step_name: str,
        payload: dict[str, Any],
        *,
        step_index: int | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Persist one completed orchestration step checkpoint + SSE event in a short transaction."""
        if not step_name or not step_name.strip():
            raise ValueError("step_name must be non-empty")
        ts = time() if now is None else float(now)
        safe_payload = redact_data(payload if isinstance(payload, dict) else {"value": payload})

        with self.connect() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    if step_index is None:
                        cur.execute(
                            "SELECT COALESCE(MAX(step_index), -1) + 1 AS next_idx FROM task_checkpoints WHERE task_id = %s",
                            (task_id,),
                        )
                        idx_row = cur.fetchone()
                        resolved_idx = int(idx_row["next_idx"] if isinstance(idx_row, dict) else idx_row[0])
                    else:
                        resolved_idx = int(step_index)

                    cur.execute(
                        """INSERT INTO task_checkpoints (task_id, step_index, step_name, payload_json, created_at)
                           VALUES (%s, %s, %s, %s::jsonb, %s)
                           ON CONFLICT (task_id, step_name) DO UPDATE SET
                               payload_json = EXCLUDED.payload_json,
                               created_at = EXCLUDED.created_at
                           RETURNING step_index""",
                        (task_id, resolved_idx, step_name.strip(), json.dumps(safe_payload, ensure_ascii=False), ts),
                    )
                    saved_row = cur.fetchone()
                    final_idx = int(saved_row["step_index"] if isinstance(saved_row, dict) else saved_row[0])

                    event_id = self._insert_event_in_tx(
                        cur,
                        task_id,
                        "step",
                        {
                            "state": "running",
                            "step": step_name.strip(),
                            "step_index": final_idx,
                            "checkpoint": safe_payload,
                        },
                        step_name=step_name.strip(),
                        now=ts,
                    )
        return {
            "task_id": task_id,
            "step_name": step_name.strip(),
            "step_index": final_idx,
            "event_id": event_id,
            "payload": safe_payload,
        }

    def load_checkpoints(self, task_id: str) -> dict[str, dict[str, Any]]:
        """Load completed step checkpoints in execution order for breakpoint resume."""
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT step_name, payload_json
                       FROM task_checkpoints
                       WHERE task_id = %s
                       ORDER BY step_index ASC, id ASC""",
                    (task_id,),
                )
                rows = cur.fetchall()
        ordered: dict[str, dict[str, Any]] = {}
        for r in rows:
            name = str(r["step_name"] if isinstance(r, dict) else r[0])
            raw_p = r["payload_json"] if isinstance(r, dict) else r[1]
            parsed = json.loads(raw_p) if isinstance(raw_p, str) else raw_p
            ordered[name] = redact_data(parsed)
        return ordered

    def finish_task(
        self,
        task_id: str,
        state: str,
        result: dict[str, Any],
        *,
        now: float | None = None,
    ) -> int:
        if state not in {"done", "failed"}:
            raise ValueError(f"Invalid terminal task state: {state}")
        ts = time() if now is None else float(now)
        safe_result = redact_data(result)
        with self.connect() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        """UPDATE tasks
                           SET state = %s, result = %s::jsonb, updated_at = %s
                           WHERE id = %s""",
                        (state, json.dumps(safe_result, ensure_ascii=False), ts, task_id),
                    )
                    event_id = self._insert_event_in_tx(
                        cur,
                        task_id,
                        state,
                        {"state": state, "result": safe_result},
                        now=ts,
                    )
        return event_id

    def execute_task_outside_transaction(
        self,
        worker_name: str,
        llm_runner: Callable[..., dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Claim a queued task, close DB tx, run slow LLM orchestration outside DB tx, then save result."""
        claimed = self.claim_next_task(worker_name)
        if claimed is None:
            return None
        task_id, payload, preview = claimed
        completed_steps = self.load_checkpoints(task_id)

        def on_step(step_name: str, step_data: dict[str, Any]) -> None:
            self.save_step_checkpoint(task_id, step_name, step_data)

        try:
            # Slow LLM execution strictly runs here with ZERO active database transaction or connection!
            result = llm_runner(
                task_id=task_id,
                payload=payload,
                preview=preview,
                on_step=on_step,
                completed_steps=completed_steps,
            )
            if completed_steps and isinstance(result, dict) and "resumed_from_steps" not in result:
                result = {**result, "resumed_from_steps": list(completed_steps.keys())}
            state = "done"
        except Exception as exc:
            state = "failed"
            result = {"error": type(exc).__name__, "detail": redact(str(exc))}

        self.finish_task(task_id, state, result)
        return {"task_id": task_id, "state": state, "result": redact_data(result)}

    def recover_interrupted_tasks(
        self,
        *,
        requeue_uncheckpointed: bool = False,
        now: float | None = None,
    ) -> dict[str, list[str]]:
        """Resume interrupted running tasks that saved step checkpoints; fail uncheckpointed ones."""
        ts = time() if now is None else float(now)
        resumed_ids: list[str] = []
        failed_ids: list[str] = []

        with self.connect() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SELECT id FROM tasks WHERE state = 'running' FOR UPDATE")
                    running = [str(r["id"] if isinstance(r, dict) else r[0]) for r in cur.fetchall()]
                    for task_id in running:
                        cur.execute(
                            """SELECT step_name FROM task_checkpoints
                               WHERE task_id = %s ORDER BY step_index ASC, id ASC""",
                            (task_id,),
                        )
                        steps = [str(r["step_name"] if isinstance(r, dict) else r[0]) for r in cur.fetchall()]
                        if steps or requeue_uncheckpointed:
                            cur.execute(
                                "UPDATE tasks SET state = 'queued', worker = NULL, updated_at = %s WHERE id = %s",
                                (ts, task_id),
                            )
                            self._insert_event_in_tx(
                                cur,
                                task_id,
                                "resumed",
                                {
                                    "state": "queued",
                                    "resumed": True,
                                    "last_completed_step": steps[-1] if steps else None,
                                    "completed_steps": steps,
                                },
                                step_name=steps[-1] if steps else None,
                                now=ts,
                            )
                            resumed_ids.append(task_id)
                        else:
                            err = {"error": "Server interrupted"}
                            cur.execute(
                                """UPDATE tasks SET state = 'failed', result = %s::jsonb, updated_at = %s
                                   WHERE id = %s""",
                                (json.dumps(err), ts, task_id),
                            )
                            self._insert_event_in_tx(
                                cur,
                                task_id,
                                "failed",
                                {"state": "failed", "result": err},
                                now=ts,
                            )
                            failed_ids.append(task_id)
        return {"resumed": resumed_ids, "failed": failed_ids}

    def lookup_task(self, task_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT state, worker, result FROM tasks WHERE id = %s", (task_id,))
                row = cur.fetchone()
        if row is None:
            return None
        state = str(row["state"] if isinstance(row, dict) else row[0])
        worker = row["worker"] if isinstance(row, dict) else row[1]
        raw_res = row["result"] if isinstance(row, dict) else row[2]
        if isinstance(raw_res, str):
            parsed_res = redact_data(json.loads(raw_res))
        elif raw_res is not None:
            parsed_res = redact_data(raw_res)
        else:
            parsed_res = None
        return {"state": state, "worker": worker, "result": parsed_res}

    def list_task_events(self, task_id: str, *, after_id: int = 0) -> list[dict[str, Any]]:
        """Return ordered SSE events after Last-Event-ID for seamless client reconnection."""
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT id, event_type, step_name, data_json, created_at
                       FROM task_events
                       WHERE task_id = %s AND id > %s
                       ORDER BY id ASC""",
                    (task_id, int(after_id)),
                )
                rows = cur.fetchall()
        events: list[dict[str, Any]] = []
        for r in rows:
            ev_id = int(r["id"] if isinstance(r, dict) else r[0])
            ev_type = str(r["event_type"] if isinstance(r, dict) else r[1])
            step = r["step_name"] if isinstance(r, dict) else r[2]
            raw_data = r["data_json"] if isinstance(r, dict) else r[3]
            created_at = float(r["created_at"] if isinstance(r, dict) else r[4])
            data = json.loads(raw_data) if isinstance(raw_data, str) else raw_data
            events.append(
                {
                    "id": ev_id,
                    "task_id": task_id,
                    "event": ev_type,
                    "step": step,
                    "data": redact_data(data),
                    "created_at": created_at,
                }
            )
        return events

    def claim_pending_outbox_events(
        self,
        *,
        now: float | None = None,
        feishu_available: bool = True,
        limit: int = 32,
    ) -> list[dict[str, Any]]:
        ts = time() if now is None else float(now)
        with self.connect() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(CLAIM_OUTBOX_SKIP_LOCKED_SQL, (ts, bool(feishu_available), int(limit)))
                    rows = cur.fetchall()
        return [redact_data(dict(r)) if isinstance(r, dict) else r for r in rows]
