"""Persistent, atomic admission limits for local server and CLI model requests."""
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import os
from pathlib import Path
from time import time

from guanwei.config import DB
from guanwei.security import audit
from guanwei.security.redis_guard import get_redis_guard
from guanwei.storage.database import connect


class RateLimited(RuntimeError):
    """The submit rate or model-call budget was exhausted."""


class ModelDisabled(RuntimeError):
    """The operator has paused model calls."""


_context = ContextVar("guanwei_model_context", default=None)


@contextmanager
def model_context(path, subject, resource):
    if not subject or not resource:
        raise ValueError("Model usage requires an actor and a resource")
    token = _context.set((Path(path), subject, resource))
    try:
        yield
    finally:
        _context.reset(token)


def _limit(name, default):
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        raise ValueError(f"{name} must be a non-negative integer") from None
    if value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def check_submit(path, subject):
    """Admit at most the configured number of submissions in a rolling minute."""
    if not subject:
        raise ValueError("Submission requires an actor")
    limit = _limit("GUANWEI_SUBMITS_PER_MINUTE", 30)
    now = time()
    now_ms = int(round(now * 1000))
    guard = get_redis_guard()
    scope_prefix = "global" if guard.is_external_redis else str(Path(path).resolve())
    decision = guard.allow_sliding_window(
        f"{scope_prefix}:{subject}",
        limit=limit,
        window_ms=60_000,
        now_ms=now_ms,
    )
    if not decision.allowed:
        raise RateLimited("提交过于频繁，请稍后重试。")

    if not guard.is_external_redis and not str(path).startswith(("postgresql://", "postgres://")):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with closing(connect(path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS security_submissions (actor TEXT NOT NULL, submitted_at REAL NOT NULL)"
            )
            db.execute("CREATE INDEX IF NOT EXISTS security_submissions_time ON security_submissions(submitted_at)")
            db.execute("CREATE INDEX IF NOT EXISTS security_submissions_actor ON security_submissions(actor)")
            db.execute("DELETE FROM security_submissions WHERE submitted_at <= ?", (now - 60,))
            db.execute("INSERT INTO security_submissions(actor,submitted_at) VALUES (?,?)", (subject, now))


def _environment_paused():
    return os.getenv("GUANWEI_MODEL_DISABLED", "").strip().casefold() not in {"", "0", "false", "no", "off"}


def _reserve_call(path, subject, resource):
    actor_limit = _limit("GUANWEI_MODEL_DAILY_CALLS", 100)
    global_limit = _limit("GUANWEI_MODEL_GLOBAL_DAILY_CALLS", 1000)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if _environment_paused() or (path.parent / "model.pause").exists():
            raise ModelDisabled("模型调用已暂停。")
        db.execute("""CREATE TABLE IF NOT EXISTS security_model_usage (
            utc_day TEXT NOT NULL, actor TEXT NOT NULL, calls INTEGER NOT NULL,
            PRIMARY KEY(utc_day, actor))""")
        day = datetime.fromtimestamp(time(), timezone.utc).date().isoformat()
        total, personal = db.execute("""SELECT COALESCE(SUM(calls), 0),
            COALESCE(MAX(CASE WHEN actor=? THEN calls END), 0)
            FROM security_model_usage WHERE utc_day=?""", (subject, day)).fetchone()
        if personal >= actor_limit or total >= global_limit:
            raise RateLimited("今日模型调用预算已用完，UTC 零点重置。")
        db.execute("""INSERT INTO security_model_usage(utc_day,actor,calls) VALUES (?,?,1)
            ON CONFLICT(utc_day,actor) DO UPDATE SET calls=calls+1""", (day, subject))
        # The reservation and its audit entry must both persist before dispatch.
        audit.record_db(db, subject, "model.call", resource)


def _usage_context(local_fallback):
    context = _context.get()
    if context is None and local_fallback:
        return (Path(DB), "local", "sdk.responses")
    return context


def before_model_call(*, local_fallback=False):
    context = _usage_context(local_fallback)
    if context is None:
        # Pure library calls can use an offline fake without a server database.
        if _environment_paused():
            raise ModelDisabled("模型调用已暂停。")
        return False
    path, subject, resource = context
    try:
        _reserve_call(path, subject, resource)
    except ModelDisabled:
        audit.record(path, subject, "model.disabled", resource)
        raise
    except RateLimited:
        audit.record(path, subject, "model.rate_limited", resource)
        raise
    return True


def audit_tool(name, *, local_fallback=False):
    context = _usage_context(local_fallback)
    if context is not None:
        path, subject, resource = context
        audit.record(path, subject, "tool." + name, resource)
