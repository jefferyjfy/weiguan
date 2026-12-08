import json
from contextlib import closing
from hashlib import sha256
from uuid import uuid4
from guanwei.config import DB
from guanwei.security import audit
from guanwei.security.redaction import redact, redact_data
from guanwei.storage.database import connect

def recover_interrupted(path=DB):
    """Single-server startup only. Mark abandoned running tasks as failed."""
    with closing(connect(path)) as db, db:
        db.execute("UPDATE tasks SET state='failed', result=? WHERE state='running'",
                   (json.dumps({"error": "Server interrupted"}),))

class IdempotencyConflict(ValueError):
    """A key already identifies a task with different inputs in this database."""


def _messages(question, log, ci):
    payload = {"question": question, "log": log}
    if ci:
        payload["ci"] = True
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def insert_task(db, question, log, preview, *, ci=False):
    """Add a redacted task inside the caller's transaction, e.g. alongside a new incident."""
    messages = _messages(redact(question), redact(log), ci)
    task_id = uuid4().hex
    db.execute("INSERT INTO tasks(id,state,messages,preview) VALUES (?,'queued',?,?)",
               (task_id, messages, preview))
    return task_id


def enqueue(question, log, preview, path=DB, *, ci=False, idempotency_key=None, subject=None):
    if subject is not None and (not subject.strip() or subject == "local" or subject.startswith(("monitor:", "system:"))):
        raise ValueError("Invalid task owner")
    request_hash = None
    if idempotency_key is not None:
        # Distinct inputs can redact to the same string. Hash the exact original
        # serialization used by legacy requests, before redacting persisted data.
        digest = sha256(b"1" if preview else b"0")
        digest.update(_messages(question, log, ci).encode("ascii"))
        request_hash = digest.digest()

    with closing(connect(path)) as db, db:
        if idempotency_key is not None:
            # Reserve the writer before lookup so competing writers see the committed winner.
            db.execute("BEGIN IMMEDIATE")
            if subject is None:
                prior = db.execute("SELECT task_id, request_hash FROM task_requests WHERE request_key=?",
                                   (idempotency_key,)).fetchone()
            else:
                prior = db.execute("SELECT task_id, request_hash FROM task_owners WHERE subject=? AND request_key=?",
                                   (subject, idempotency_key)).fetchone()
            if prior:
                if prior[1] != request_hash:
                    raise IdempotencyConflict("Idempotency-Key already used with different task inputs")
                return prior[0]
        task_id = insert_task(db, question, log, preview, ci=ci)
        if subject is not None:
            db.execute("INSERT INTO task_owners(task_id,subject,request_key,request_hash) VALUES (?,?,?,?)",
                       (task_id, subject, idempotency_key, request_hash))
        elif idempotency_key is not None:
            db.execute("INSERT INTO task_requests(request_key,task_id,request_hash) VALUES (?,?,?)",
                       (idempotency_key, task_id, request_hash))
        audit.record_db(db, subject or "local", "task.submit", task_id)
    return task_id

def claim(db, worker):
    with db:
        row = db.execute("""
            UPDATE tasks SET state='running', worker=?
            WHERE id=(SELECT id FROM tasks WHERE state='queued' ORDER BY rowid LIMIT 1)
            RETURNING id, messages, preview
        """, (worker,)).fetchone()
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
    with db:
        db.execute("UPDATE tasks SET state=?, result=? WHERE id=?",
                   (state, json.dumps(redact_data(result)), task_id))

def lookup(task_id, path=DB):
    with closing(connect(path)) as db:
        row = db.execute("SELECT state,worker,result FROM tasks WHERE id=?", (task_id,)).fetchone()
    if row is None:
        return None
    return {"state": row[0], "worker": row[1], "result": redact_data(json.loads(row[2])) if row[2] else None}


def _access(db, task_id):
    row = db.execute("""SELECT o.subject FROM tasks t LEFT JOIN task_owners o ON o.task_id=t.id
                        WHERE t.id=?""", (task_id,)).fetchone()
    if row is None:
        return None
    if row[0] is not None:
        return row[0], None
    # Monitoring is optional in a task-only database. The incident is the source
    # of truth for both old and new diagnostics; never trust a submitted task label.
    if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='monitor_incidents'").fetchone():
        incident = db.execute("SELECT target FROM monitor_incidents WHERE diagnosis_task_id=?", (task_id,)).fetchone()
        if incident:
            return None, incident[0]
    return None, None


def task_access(task_id, path=DB):
    """Return (owner, monitor target), (None, None) for local tasks, or None if missing."""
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
