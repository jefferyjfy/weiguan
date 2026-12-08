"""Cross-task long-term episodic memory stored in SQLite.

Only operator-confirmed incident root causes and explicit operator preferences
are persisted (never unverified model guesses) to prevent memory poisoning.
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from time import time

from guanwei.config import DB
from guanwei.security import audit
from guanwei.security.redaction import redact
from guanwei.storage.database import connect

VALID_SCOPES = frozenset({"service", "actor"})
VALID_KINDS = frozenset({"confirmed_root_cause", "operator_preference"})
MAX_SUMMARY_CHARS = 500


def initialize(path: Path = DB) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""
            CREATE TABLE IF NOT EXISTS agent_memories (
                id INTEGER PRIMARY KEY,
                scope TEXT NOT NULL CHECK (scope IN ('service', 'actor')),
                scope_key TEXT NOT NULL,
                kind TEXT NOT NULL CHECK (kind IN ('confirmed_root_cause', 'operator_preference')),
                summary TEXT NOT NULL,
                source_id TEXT,
                confirmed_by TEXT NOT NULL,
                created_at REAL NOT NULL
            )""")
        db.execute("""
            CREATE INDEX IF NOT EXISTS agent_memories_lookup
                ON agent_memories(scope, scope_key, created_at DESC, id DESC)""")


def remember(
    path: Path,
    scope: str,
    scope_key: str,
    summary: str,
    *,
    kind: str = "confirmed_root_cause",
    source_id: str | None = None,
    confirmed_by: str = "local",
    now: float | None = None,
) -> dict:
    if scope not in VALID_SCOPES:
        raise ValueError("scope must be 'service' or 'actor'")
    if kind not in VALID_KINDS:
        raise ValueError("kind must be 'confirmed_root_cause' or 'operator_preference'")
    key = scope_key.strip() if isinstance(scope_key, str) else ""
    text = summary.strip() if isinstance(summary, str) else ""
    actor = confirmed_by.strip() if isinstance(confirmed_by, str) else ""
    if not key or not text or not actor:
        raise ValueError("scope_key, summary and confirmed_by must be non-empty")

    safe_text = redact(text)[:MAX_SUMMARY_CHARS]
    ts = time() if now is None else float(now)
    initialize(path)
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        mem_id = db.execute(
            """INSERT INTO agent_memories(scope, scope_key, kind, summary, source_id, confirmed_by, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (scope, key, kind, safe_text, source_id, actor, ts),
        ).lastrowid
        audit.record_db(db, actor, "memory.write", f"{scope}:{key}#{mem_id}")
    return {
        "id": mem_id,
        "scope": scope,
        "scope_key": key,
        "kind": kind,
        "summary": safe_text,
        "source_id": source_id,
        "confirmed_by": actor,
        "created_at": ts,
    }


def recall(
    path: Path,
    *,
    service: str | None = None,
    actor: str | None = None,
    limit: int = 3,
) -> list[dict]:
    if limit <= 0 or (not service and not actor):
        return []
    db_path = Path(path)
    if not db_path.exists():
        return []
    clauses: list[str] = []
    params: list[object] = []
    if service:
        clauses.append("(scope='service' AND scope_key=?)")
        params.append(service.strip())
    if actor:
        clauses.append("(scope='actor' AND scope_key=?)")
        params.append(actor.strip())
    params.append(int(limit))
    with closing(connect(db_path)) as db:
        db.row_factory = sqlite3.Row
        exists = db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='agent_memories'"
        ).fetchone()
        if not exists:
            return []
        rows = db.execute(
            f"SELECT * FROM agent_memories WHERE {' OR '.join(clauses)} "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            params,
        ).fetchall()
    return [
        {
            "id": r["id"],
            "scope": r["scope"],
            "scope_key": r["scope_key"],
            "kind": r["kind"],
            "summary": redact(r["summary"]),
            "source_id": r["source_id"],
            "confirmed_by": r["confirmed_by"],
            "created_at": r["created_at"],
        }
        for r in rows
    ]


def recall_for_subject(path: Path, subject: str | None, *, limit: int = 3) -> list[dict]:
    if not subject:
        return []
    if subject.startswith("monitor:"):
        return recall(path, service=subject.removeprefix("monitor:"), limit=limit)
    return recall(path, actor=subject, limit=limit)


def format_memories(memories: list[dict]) -> list[str]:
    return [
        f"[{m['scope']}:{m['scope_key']} / {m['kind']}] {redact(m['summary'])}"
        for m in memories
        if isinstance(m, dict) and m.get("summary")
    ]
