"""Cross-task long-term episodic memory stored in SQLite, indexed by error signature.

Only operator-confirmed incident root causes and explicit operator preferences
are persisted (never unverified model guesses) to prevent memory poisoning.
"""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
import re
import sqlite3
from time import time

from guanwei.config import DB
from guanwei.security import audit
from guanwei.security.redaction import redact
from guanwei.security.redis_guard import normalize_error_signature
from guanwei.storage.database import connect

VALID_SCOPES = frozenset({"service", "actor"})
VALID_KINDS = frozenset({"confirmed_root_cause", "operator_preference"})
MAX_SUMMARY_CHARS = 500
_TOKEN_RE = re.compile(r"[a-zA-Z_][a-zA-Z0-9_.-]{2,}|[\u4e00-\u9fff]{2,}")


def _extract_tokens(text: str) -> set[str]:
    return {tok.casefold() for tok in _TOKEN_RE.findall(redact(text or ""))}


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
                error_signature TEXT,
                summary TEXT NOT NULL,
                source_id TEXT,
                confirmed_by TEXT NOT NULL,
                created_at REAL NOT NULL
            )""")
        cols = {r[1] for r in db.execute("PRAGMA table_info(agent_memories)")}
        if "error_signature" not in cols:
            db.execute("ALTER TABLE agent_memories ADD COLUMN error_signature TEXT")
        db.execute("""
            CREATE INDEX IF NOT EXISTS agent_memories_lookup
                ON agent_memories(scope, scope_key, created_at DESC, id DESC)""")
        db.execute("""
            CREATE INDEX IF NOT EXISTS agent_memories_sig_lookup
                ON agent_memories(error_signature, created_at DESC, id DESC)""")


def _row_to_dict(r: sqlite3.Row) -> dict:
    keys = r.keys()
    return {
        "id": r["id"],
        "scope": r["scope"],
        "scope_key": r["scope_key"],
        "kind": r["kind"],
        "error_signature": r["error_signature"] if "error_signature" in keys else None,
        "summary": redact(r["summary"]),
        "source_id": r["source_id"],
        "confirmed_by": r["confirmed_by"],
        "created_at": r["created_at"],
    }


def remember(
    path: Path,
    scope: str,
    scope_key: str,
    summary: str,
    *,
    kind: str = "confirmed_root_cause",
    error_text: str | None = None,
    error_signature: str | None = None,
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
    sig = (
        error_signature.strip()
        if isinstance(error_signature, str) and error_signature.strip()
        else normalize_error_signature(error_text if error_text else safe_text)
    )
    ts = time() if now is None else float(now)
    initialize(path)
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        mem_id = db.execute(
            """INSERT INTO agent_memories(
                   scope, scope_key, kind, error_signature, summary, source_id, confirmed_by, created_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (scope, key, kind, sig, safe_text, source_id, actor, ts),
        ).lastrowid
        audit.record_db(db, actor, "memory.write", f"{scope}:{key}#{mem_id}")
    return {
        "id": mem_id,
        "scope": scope,
        "scope_key": key,
        "kind": kind,
        "error_signature": sig,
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
    error_text: str | None = None,
    limit: int = 3,
) -> list[dict]:
    if limit <= 0 or (not service and not actor and not error_text):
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

    where_sql = f" WHERE {' OR '.join(clauses)} " if clauses else ""
    fetch_cap = max(int(limit) * 6, 20) if error_text else int(limit)
    params.append(fetch_cap)

    with closing(connect(db_path)) as db:
        db.row_factory = sqlite3.Row
        exists = db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='agent_memories'"
        ).fetchone()
        if not exists:
            return []
        rows = db.execute(
            f"SELECT * FROM agent_memories{where_sql}"
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            params,
        ).fetchall()

    items = [_row_to_dict(r) for r in rows]
    if not error_text or not items:
        return items[: int(limit)]

    target_sig = normalize_error_signature(error_text)
    query_tokens = _extract_tokens(error_text)

    def _rank_key(idx_and_item: tuple[int, dict]) -> tuple[int, int, int]:
        idx, item = idx_and_item
        exact_sig = 1 if item.get("error_signature") == target_sig else 0
        overlap = len(query_tokens & _extract_tokens(item["summary"])) if query_tokens else 0
        return (exact_sig, overlap, -idx)

    ranked = [item for _, item in sorted(enumerate(items), key=_rank_key, reverse=True)]
    return ranked[: int(limit)]


def recall_by_error_signature(
    path: Path,
    error_text_or_sig: str,
    *,
    is_signature: bool = False,
    service: str | None = None,
    limit: int = 3,
) -> list[dict]:
    """Retrieve historical confirmed experiences matching an error fingerprint or stacktrace."""
    if limit <= 0 or not error_text_or_sig or not error_text_or_sig.strip():
        return []
    db_path = Path(path)
    if not db_path.exists():
        return []
    sig = (
        error_text_or_sig.strip()
        if is_signature
        else normalize_error_signature(error_text_or_sig)
    )
    with closing(connect(db_path)) as db:
        db.row_factory = sqlite3.Row
        exists = db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='agent_memories'"
        ).fetchone()
        if not exists:
            return []
        cols = {r[1] for r in db.execute("PRAGMA table_info(agent_memories)")}
        if "error_signature" not in cols:
            return []
        if service:
            exact_rows = db.execute(
                """SELECT * FROM agent_memories
                   WHERE error_signature=? AND scope='service' AND scope_key=?
                   ORDER BY created_at DESC, id DESC LIMIT ?""",
                (sig, service.strip(), int(limit)),
            ).fetchall()
        else:
            exact_rows = db.execute(
                """SELECT * FROM agent_memories
                   WHERE error_signature=?
                   ORDER BY created_at DESC, id DESC LIMIT ?""",
                (sig, int(limit)),
            ).fetchall()

    results = [_row_to_dict(r) for r in exact_rows]
    if len(results) >= limit or is_signature:
        return results[: int(limit)]

    seen_ids = {r["id"] for r in results}
    fallback = recall(path, service=service, error_text=error_text_or_sig, limit=int(limit) + len(seen_ids))
    query_tokens = _extract_tokens(error_text_or_sig)
    for item in fallback:
        if item["id"] in seen_ids:
            continue
        if query_tokens and (query_tokens & _extract_tokens(item["summary"])):
            results.append(item)
            seen_ids.add(item["id"])
            if len(results) >= limit:
                break
    return results


def recall_for_subject(
    path: Path,
    subject: str | None,
    *,
    limit: int = 3,
    error_text: str | None = None,
) -> list[dict]:
    if not subject:
        return []
    if subject.startswith("monitor:"):
        return recall(path, service=subject.removeprefix("monitor:"), error_text=error_text, limit=limit)
    return recall(path, actor=subject, error_text=error_text, limit=limit)


def format_memories(memories: list[dict]) -> list[str]:
    return [
        f"[{m['scope']}:{m['scope_key']} / {m['kind']}] {redact(m['summary'])}"
        for m in memories
        if isinstance(m, dict) and m.get("summary")
    ]
