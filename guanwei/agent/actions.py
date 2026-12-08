"""Human-in-the-loop (HITL) action proposal, atomic approval, and allowlisted execution."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from time import time
from uuid import uuid4

from guanwei.config import DB
from guanwei.memory import long_term
from guanwei.security import audit
from guanwei.security.redaction import redact, redact_data
from guanwei.storage.database import connect

ALLOWED_ACTIONS = frozenset({"rerun_probe", "save_confirmed_memory", "create_ticket_draft"})
VALID_STATES = frozenset({"pending", "approved", "rejected", "executed", "failed"})


class ActionConflict(ValueError):
    """Raised when an action was already approved, rejected, or executed."""


def initialize(path: Path = DB) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""
            CREATE TABLE IF NOT EXISTS pending_actions (
                id TEXT PRIMARY KEY,
                task_id TEXT,
                target TEXT,
                action_type TEXT NOT NULL CHECK (
                    action_type IN ('rerun_probe', 'save_confirmed_memory', 'create_ticket_draft')
                ),
                params_json TEXT NOT NULL,
                reason TEXT NOT NULL,
                state TEXT NOT NULL CHECK (
                    state IN ('pending', 'approved', 'rejected', 'executed', 'failed')
                ),
                proposed_by TEXT NOT NULL,
                created_at REAL NOT NULL,
                decided_by TEXT,
                decided_at REAL,
                result_json TEXT
            )""")
        db.execute("""
            CREATE INDEX IF NOT EXISTS pending_actions_state
                ON pending_actions(state, created_at DESC)""")


def _format_row(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "task_id": row["task_id"],
        "target": row["target"],
        "action_type": row["action_type"],
        "params": redact_data(json.loads(row["params_json"])),
        "reason": redact(row["reason"]),
        "state": row["state"],
        "proposed_by": row["proposed_by"],
        "created_at": row["created_at"],
        "decided_by": row["decided_by"],
        "decided_at": row["decided_at"],
        "result": redact_data(json.loads(row["result_json"])) if row["result_json"] else None,
    }


def propose(
    path: Path,
    action_type: str,
    params: dict,
    reason: str,
    *,
    task_id: str | None = None,
    target: str | None = None,
    proposed_by: str = "agent",
    now: float | None = None,
) -> dict:
    if action_type not in ALLOWED_ACTIONS:
        raise ValueError(f"Unsupported action_type: {action_type}")
    if not isinstance(params, dict):
        raise ValueError("params must be a JSON object")
    clean_reason = redact(reason.strip()) if isinstance(reason, str) else ""
    if not clean_reason:
        raise ValueError("reason must be non-empty")

    safe_params = redact_data(params)
    action_id = uuid4().hex
    ts = time() if now is None else float(now)
    initialize(path)
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            """INSERT INTO pending_actions(
                   id, task_id, target, action_type, params_json, reason,
                   state, proposed_by, created_at
               ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)""",
            (
                action_id,
                task_id,
                target.strip() if isinstance(target, str) and target.strip() else None,
                action_type,
                json.dumps(safe_params, ensure_ascii=False),
                clean_reason[:500],
                proposed_by,
                ts,
            ),
        )
        audit.record_db(db, proposed_by, "action.propose", f"{action_type}:{action_id}")
    return get_action(path, action_id)


def get_action(path: Path, action_id: str) -> dict | None:
    db_path = Path(path)
    if not db_path.exists():
        return None
    with closing(connect(db_path)) as db:
        db.row_factory = sqlite3.Row
        exists = db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='pending_actions'"
        ).fetchone()
        if not exists:
            return None
        row = db.execute("SELECT * FROM pending_actions WHERE id=?", (action_id,)).fetchone()
        return _format_row(row) if row is not None else None


def list_actions(
    path: Path,
    *,
    state: str | None = None,
    targets: frozenset[str] | set[str] | list[str] | None = None,
    limit: int = 50,
) -> list[dict]:
    if state is not None and state not in VALID_STATES:
        raise ValueError(f"Invalid state: {state}")
    db_path = Path(path)
    if not db_path.exists():
        return []
    clauses: list[str] = []
    params: list[object] = []
    if state is not None:
        clauses.append("state=?")
        params.append(state)
    if targets is not None:
        names = tuple(dict.fromkeys(targets))
        if not names:
            clauses.append("target IS NULL")
        else:
            placeholders = ",".join("?" for _ in names)
            clauses.append(f"(target IS NULL OR target IN ({placeholders}))")
            params.extend(names)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(int(limit), 200)))
    with closing(connect(db_path)) as db:
        db.row_factory = sqlite3.Row
        exists = db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='pending_actions'"
        ).fetchone()
        if not exists:
            return []
        rows = db.execute(
            f"SELECT * FROM pending_actions{where} ORDER BY created_at DESC, rowid DESC LIMIT ?",
            params,
        ).fetchall()
        return [_format_row(r) for r in rows]


def reject(path: Path, action_id: str, decided_by: str, *, now: float | None = None) -> dict | None:
    actor = decided_by.strip() if isinstance(decided_by, str) else ""
    if not actor:
        raise ValueError("decided_by must be non-empty")
    initialize(path)
    ts = time() if now is None else float(now)
    with closing(connect(path)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT state FROM pending_actions WHERE id=?", (action_id,)).fetchone()
        if row is None:
            return None
        if row["state"] != "pending":
            raise ActionConflict(f"Action {action_id} is already {row['state']}.")
        db.execute(
            "UPDATE pending_actions SET state='rejected', decided_by=?, decided_at=? WHERE id=? AND state='pending'",
            (actor, ts, action_id),
        )
        audit.record_db(db, actor, "action.reject", action_id)
    return get_action(path, action_id)


def _default_execute(path: Path, action: dict, decided_by: str) -> dict:
    kind = action["action_type"]
    params = action["params"]
    if kind == "save_confirmed_memory":
        scope = params.get("scope", "service" if action["target"] else "actor")
        scope_key = params.get("scope_key") or action["target"] or decided_by
        summary = params.get("summary") or action["reason"]
        mem_kind = params.get("kind", "confirmed_root_cause")
        saved = long_term.remember(
            path,
            scope,
            scope_key,
            summary,
            kind=mem_kind,
            source_id=action["task_id"] or action["id"],
            confirmed_by=decided_by,
        )
        return {"memory_id": saved["id"], "scope": saved["scope"], "scope_key": saved["scope_key"]}

    if kind == "create_ticket_draft":
        return {
            "status": "draft_created",
            "target": action["target"],
            "title": redact(str(params.get("title") or f"Incident follow-up: {action['target'] or 'general'}")),
            "summary": redact(str(params.get("summary") or action["reason"])),
        }

    if kind == "rerun_probe":
        return {
            "status": "probe_scheduled",
            "target": action["target"] or params.get("target"),
        }

    raise ValueError(f"No executor registered for {kind}")


def approve_and_execute(
    path: Path,
    action_id: str,
    decided_by: str,
    *,
    executor=None,
    now: float | None = None,
) -> dict | None:
    actor = decided_by.strip() if isinstance(decided_by, str) else ""
    if not actor:
        raise ValueError("decided_by must be non-empty")
    initialize(path)
    ts = time() if now is None else float(now)

    # Atomically claim the pending -> approved transition so concurrent approvals
    # can never execute the same action twice.
    with closing(connect(path)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM pending_actions WHERE id=?", (action_id,)).fetchone()
        if row is None:
            return None
        if row["state"] != "pending":
            raise ActionConflict(f"Action {action_id} is already {row['state']}.")
        db.execute(
            "UPDATE pending_actions SET state='approved', decided_by=?, decided_at=? WHERE id=? AND state='pending'",
            (actor, ts, action_id),
        )
        audit.record_db(db, actor, "action.approve", action_id)
        action = _format_row(row)

    run = executor or _default_execute
    try:
        outcome = redact_data(run(path, action, actor))
        final_state = "executed"
    except Exception as exc:
        outcome = {"error": redact(f"{type(exc).__name__}: {exc}")}
        final_state = "failed"

    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "UPDATE pending_actions SET state=?, result_json=? WHERE id=?",
            (final_state, json.dumps(outcome, ensure_ascii=False), action_id),
        )
        audit.record_db(db, actor, f"action.{final_state}", action_id)
    return get_action(path, action_id)
