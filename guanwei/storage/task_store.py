import json
import sqlite3
from contextlib import closing
from hashlib import sha256
from time import time
from typing import Any, Callable, Sequence
from uuid import uuid4

from guanwei.config import DB, get_database_url
from guanwei.security import audit
from guanwei.security.redaction import redact, redact_data
from guanwei.storage.database import connect, ensure_checkpoint_tables, is_postgres_url


class IdempotencyConflict(ValueError):
    """A key already identifies a task with different inputs in this database."""


def _pg_store_for(path):
    pg_url = str(path) if is_postgres_url(path) else (get_database_url() if path == DB else None)
    if pg_url:
        from guanwei.storage.postgres_store import PostgresStore
        return PostgresStore(pg_url)
    return None


def recover_interrupted(path=DB, *, requeue_uncheckpointed: bool = False):
    """Startup recovery: requeue checkpointed tasks to resume from last step; fail uncheckpointed ones."""
    pg = _pg_store_for(path)
    if pg is not None:
        return pg.recover_interrupted_tasks(requeue_uncheckpointed=requeue_uncheckpointed)

    ts = time()
    resumed_ids: list[str] = []
    failed_ids: list[str] = []
    with closing(connect(path)) as db, db:
        ensure_checkpoint_tables(db)
        running_ids = [r[0] for r in db.execute("SELECT id FROM tasks WHERE state='running'").fetchall()]
        for task_id in running_ids:
            steps = [
                r[0]
                for r in db.execute(
                    "SELECT step_name FROM task_checkpoints WHERE task_id=? ORDER BY step_index ASC, id ASC",
                    (task_id,),
                ).fetchall()
            ]
            if steps or requeue_uncheckpointed:
                db.execute("UPDATE tasks SET state='queued', worker=NULL WHERE id=?", (task_id,))
                db.execute(
                    """INSERT INTO task_events(task_id, event_type, step_name, data_json, created_at)
                       VALUES (?, 'resumed', ?, ?, ?)""",
                    (
                        task_id,
                        steps[-1] if steps else None,
                        json.dumps(
                            {
                                "state": "queued",
                                "resumed": True,
                                "last_completed_step": steps[-1] if steps else None,
                                "completed_steps": steps,
                            },
                            ensure_ascii=False,
                        ),
                        ts,
                    ),
                )
                resumed_ids.append(task_id)
            else:
                err = {"error": "Server interrupted"}
                db.execute(
                    "UPDATE tasks SET state='failed', result=? WHERE id=?",
                    (json.dumps(err), task_id),
                )
                db.execute(
                    """INSERT INTO task_events(task_id, event_type, step_name, data_json, created_at)
                       VALUES (?, 'failed', NULL, ?, ?)""",
                    (task_id, json.dumps({"state": "failed", "result": err}), ts),
                )
                failed_ids.append(task_id)
    return {"resumed": resumed_ids, "failed": failed_ids}


def _messages(question, log, ci, extra: dict[str, Any] | None = None):
    payload: dict[str, Any] = {"question": question, "log": log}
    if ci:
        payload["ci"] = True
    if extra:
        for k, v in extra.items():
            if v is not None and k not in payload:
                payload[k] = v
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def insert_task(db, question, log, preview, *, ci=False, extra: dict[str, Any] | None = None):
    """Add a redacted task inside the caller's transaction, e.g. alongside a new incident."""
    safe_extra = redact_data(extra) if extra else None
    messages = _messages(redact(question), redact(log), ci, safe_extra)
    task_id = uuid4().hex
    db.execute(
        "INSERT INTO tasks(id,state,messages,preview) VALUES (?,'queued',?,?)",
        (task_id, messages, preview),
    )
    if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='task_events'").fetchone():
        db.execute(
            """INSERT INTO task_events(task_id, event_type, step_name, data_json, created_at)
               VALUES (?, 'queued', NULL, ?, ?)""",
            (
                task_id,
                json.dumps({"state": "queued", "task_id": task_id, "preview": bool(preview)}, ensure_ascii=False),
                time(),
            ),
        )
    return task_id


def enqueue(
    question,
    log,
    preview,
    path=DB,
    *,
    ci=False,
    idempotency_key=None,
    subject=None,
    extra: dict[str, Any] | None = None,
):
    pg = _pg_store_for(path)
    if pg is not None:
        from guanwei.storage.postgres_store import PostgresIdempotencyConflict
        try:
            return pg.enqueue_task(
                question,
                log,
                bool(preview),
                ci=ci,
                idempotency_key=idempotency_key,
                subject=subject,
                extra=extra,
            )
        except PostgresIdempotencyConflict as exc:
            raise IdempotencyConflict(str(exc)) from exc

    if subject is not None and (not subject.strip() or subject == "local" or subject.startswith(("monitor:", "system:"))):
        raise ValueError("Invalid task owner")
    request_hash = None
    if idempotency_key is not None:
        # Distinct inputs can redact to the same string. Hash the exact original
        # serialization used by legacy requests, before redacting persisted data.
        digest = sha256(b"1" if preview else b"0")
        digest.update(_messages(question, log, ci, extra).encode("ascii"))
        request_hash = digest.digest()

    with closing(connect(path)) as db, db:
        if idempotency_key is not None:
            # Reserve the writer before lookup so competing writers see the committed winner.
            db.execute("BEGIN IMMEDIATE")
            if subject is None:
                prior = db.execute(
                    "SELECT task_id, request_hash FROM task_requests WHERE request_key=?",
                    (idempotency_key,),
                ).fetchone()
            else:
                prior = db.execute(
                    "SELECT task_id, request_hash FROM task_owners WHERE subject=? AND request_key=?",
                    (subject, idempotency_key),
                ).fetchone()
            if prior:
                if prior[1] != request_hash:
                    raise IdempotencyConflict("Idempotency-Key already used with different task inputs")
                return prior[0]
        task_id = insert_task(db, question, log, preview, ci=ci, extra=extra)
        if subject is not None:
            db.execute(
                "INSERT INTO task_owners(task_id,subject,request_key,request_hash) VALUES (?,?,?,?)",
                (task_id, subject, idempotency_key, request_hash),
            )
        elif idempotency_key is not None:
            db.execute(
                "INSERT INTO task_requests(request_key,task_id,request_hash) VALUES (?,?,?)",
                (idempotency_key, task_id, request_hash),
            )
        audit.record_db(db, subject or "local", "task.submit", task_id)
    return task_id


def claim(db, worker):
    with db:
        row = db.execute(
            """
            UPDATE tasks SET state='running', worker=?
            WHERE id=(SELECT id FROM tasks WHERE state='queued' ORDER BY rowid LIMIT 1)
            RETURNING id, messages, preview
            """,
            (worker,),
        ).fetchone()
        if row is not None and db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='task_events'"
        ).fetchone():
            db.execute(
                """INSERT INTO task_events(task_id, event_type, step_name, data_json, created_at)
                   VALUES (?, 'running', NULL, ?, ?)""",
                (row[0], json.dumps({"state": "running", "worker": worker}, ensure_ascii=False), time()),
            )
    if row is None:
        return None
    # Old queued payloads can predate input redaction. Parse before scrubbing so
    # secrets in JSON-escaped strings are treated the same as new submissions.
    try:
        payload = json.dumps(redact_data(json.loads(row[1])))
    except (TypeError, ValueError):
        payload = ""  # The worker records a failed task for malformed legacy JSON.
    return row[0], payload, row[2]


def finish(db, task_id, state, result):
    safe_result = redact_data(result)
    with db:
        db.execute(
            "UPDATE tasks SET state=?, result=? WHERE id=?",
            (state, json.dumps(safe_result), task_id),
        )
        if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='task_events'").fetchone():
            db.execute(
                """INSERT INTO task_events(task_id, event_type, step_name, data_json, created_at)
                   VALUES (?, ?, NULL, ?, ?)""",
                (
                    task_id,
                    state,
                    json.dumps({"state": state, "result": safe_result}, ensure_ascii=False),
                    time(),
                ),
            )


def save_checkpoint(
    path,
    task_id: str,
    step_name: str,
    payload: dict[str, Any],
    *,
    step_index: int | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Persist one completed agent step checkpoint and append an SSE stream event."""
    pg = _pg_store_for(path)
    if pg is not None:
        return pg.save_step_checkpoint(task_id, step_name, payload, step_index=step_index, now=now)

    if not step_name or not step_name.strip():
        raise ValueError("step_name must be non-empty")
    clean_step = step_name.strip()
    ts = time() if now is None else float(now)
    safe_payload = redact_data(payload if isinstance(payload, dict) else {"value": payload})

    with closing(connect(path)) as db, db:
        ensure_checkpoint_tables(db)
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute(
            "SELECT step_index FROM task_checkpoints WHERE task_id=? AND step_name=?",
            (task_id, clean_step),
        ).fetchone()
        if existing is not None:
            resolved_idx = int(existing[0])
            db.execute(
                "UPDATE task_checkpoints SET payload_json=?, created_at=? WHERE task_id=? AND step_name=?",
                (json.dumps(safe_payload, ensure_ascii=False), ts, task_id, clean_step),
            )
        else:
            if step_index is None:
                next_idx, = db.execute(
                    "SELECT COALESCE(MAX(step_index), -1) + 1 FROM task_checkpoints WHERE task_id=?",
                    (task_id,),
                ).fetchone()
                resolved_idx = int(next_idx)
            else:
                resolved_idx = int(step_index)
            db.execute(
                """INSERT INTO task_checkpoints(task_id, step_index, step_name, payload_json, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (task_id, resolved_idx, clean_step, json.dumps(safe_payload, ensure_ascii=False), ts),
            )

        cur = db.execute(
            """INSERT INTO task_events(task_id, event_type, step_name, data_json, created_at)
               VALUES (?, 'step', ?, ?, ?)""",
            (
                task_id,
                clean_step,
                json.dumps(
                    {
                        "state": "running",
                        "step": clean_step,
                        "step_index": resolved_idx,
                        "checkpoint": safe_payload,
                    },
                    ensure_ascii=False,
                ),
                ts,
            ),
        )
        event_id = int(cur.lastrowid)

    return {
        "task_id": task_id,
        "step_name": clean_step,
        "step_index": resolved_idx,
        "event_id": event_id,
        "payload": safe_payload,
    }


def get_checkpoints(path, task_id: str) -> dict[str, dict[str, Any]]:
    """Return completed step checkpoints for task_id in execution order."""
    pg = _pg_store_for(path)
    if pg is not None:
        return pg.load_checkpoints(task_id)

    with closing(connect(path)) as db:
        if not db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='task_checkpoints'"
        ).fetchone():
            return {}
        rows = db.execute(
            """SELECT step_name, payload_json FROM task_checkpoints
               WHERE task_id=? ORDER BY step_index ASC, id ASC""",
            (task_id,),
        ).fetchall()
    return {name: redact_data(json.loads(raw)) for name, raw in rows}


def list_events(path, task_id: str, *, after_id: int = 0) -> list[dict[str, Any]]:
    """Return ordered SSE task events with id > after_id for Last-Event-ID replay."""
    pg = _pg_store_for(path)
    if pg is not None:
        return pg.list_task_events(task_id, after_id=after_id)

    with closing(connect(path)) as db:
        db.row_factory = sqlite3.Row
        if not db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='task_events'"
        ).fetchone():
            return []
        rows = db.execute(
            """SELECT id, event_type, step_name, data_json, created_at
               FROM task_events
               WHERE task_id=? AND id>?
               ORDER BY id ASC""",
            (task_id, int(after_id)),
        ).fetchall()
    return [
        {
            "id": int(r["id"]),
            "task_id": task_id,
            "event": r["event_type"],
            "step": r["step_name"],
            "data": redact_data(json.loads(r["data_json"])),
            "created_at": float(r["created_at"]),
        }
        for r in rows
    ]


def run_resumable_steps(
    path,
    task_id: str,
    steps: Sequence[tuple[str, Callable[[dict[str, dict[str, Any]]], dict[str, Any]]]],
) -> dict[str, dict[str, Any]]:
    """Execute a multi-step pipeline outside DB transactions, skipping already-checkpointed steps."""
    completed = get_checkpoints(path, task_id)
    for idx, (step_name, fn) in enumerate(steps):
        if step_name in completed:
            continue
        output = fn(dict(completed))
        saved = save_checkpoint(path, task_id, step_name, output, step_index=idx)
        completed[step_name] = saved["payload"]
    return completed


def lookup(task_id, path=DB):
    pg = _pg_store_for(path)
    if pg is not None:
        return pg.lookup_task(task_id)

    with closing(connect(path)) as db:
        row = db.execute("SELECT state,worker,result FROM tasks WHERE id=?", (task_id,)).fetchone()
    if row is None:
        return None
    return {
        "state": row[0],
        "worker": row[1],
        "result": redact_data(json.loads(row[2])) if row[2] else None,
    }


def _access(db, task_id):
    row = db.execute(
        """SELECT o.subject FROM tasks t LEFT JOIN task_owners o ON o.task_id=t.id
           WHERE t.id=?""",
        (task_id,),
    ).fetchone()
    if row is None:
        return None
    if row[0] is not None:
        return row[0], None
    # Monitoring is optional in a task-only database. The incident is the source
    # of truth for both old and new diagnostics; never trust a submitted task label.
    if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='monitor_incidents'").fetchone():
        incident = db.execute(
            "SELECT target FROM monitor_incidents WHERE diagnosis_task_id=?", (task_id,)
        ).fetchone()
        if incident:
            return None, incident[0]
    return None, None


def task_access(task_id, path=DB):
    """Return (owner, monitor target), (None, None) for local tasks, or None if missing."""
    pg = _pg_store_for(path)
    if pg is not None:
        with pg.connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT o.subject FROM tasks t LEFT JOIN task_owners o ON o.task_id = t.id
                       WHERE t.id = %s""",
                    (task_id,),
                )
                row = cur.fetchone()
                if row is None:
                    return None
                subj = row["subject"] if isinstance(row, dict) else row[0]
                if subj is not None:
                    return subj, None
                cur.execute(
                    "SELECT target FROM monitor_incidents WHERE diagnosis_task_id = %s",
                    (task_id,),
                )
                inc = cur.fetchone()
                if inc is not None:
                    return None, (inc["target"] if isinstance(inc, dict) else inc[0])
                return None, None

    with closing(connect(path)) as db:
        return _access(db, task_id)


def task_actor(db, task_id) -> str:
    access = _access(db, task_id)
    if access is None:
        raise LookupError("Unknown task")
    owner, target = access
    if owner is not None:
        return owner
    return f"monitor:{target}" if target is not None else "local"
