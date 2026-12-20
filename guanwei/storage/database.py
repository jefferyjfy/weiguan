import sqlite3
import threading
from contextlib import closing
from pathlib import Path

from guanwei.config import DB, get_database_url

_wal_lock = threading.Lock()
_wal_configured: set[tuple[str, int]] = set()


def is_postgres_url(target) -> bool:
    return isinstance(target, str) and target.strip().startswith(("postgresql://", "postgres://"))


def connect(path=DB):
    db = sqlite3.connect(path, timeout=10)
    db.execute("PRAGMA busy_timeout=5000")
    db.execute("PRAGMA foreign_keys=ON")
    if str(path) != ":memory:":
        try:
            p = Path(path).resolve()
            inode_sig = (str(p), p.stat().st_ctime_ns if p.exists() else 0)
        except OSError:
            inode_sig = (str(path), 0)
        if inode_sig not in _wal_configured:
            with _wal_lock:
                if inode_sig not in _wal_configured:
                    db.execute("PRAGMA journal_mode=WAL")
                    try:
                        p = Path(path).resolve()
                        _wal_configured.add((str(p), p.stat().st_ctime_ns if p.exists() else 0))
                    except OSError:
                        pass
    db.execute("PRAGMA synchronous=NORMAL")
    return db


def ensure_checkpoint_tables(db) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS task_checkpoints (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        step_index INTEGER NOT NULL,
        step_name TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        created_at REAL NOT NULL,
        UNIQUE(task_id, step_name))""")
    db.execute("""CREATE INDEX IF NOT EXISTS idx_task_checkpoints_order
        ON task_checkpoints(task_id, step_index, id)""")
    db.execute("""CREATE TABLE IF NOT EXISTS task_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        event_type TEXT NOT NULL,
        step_name TEXT,
        data_json TEXT NOT NULL,
        created_at REAL NOT NULL)""")
    db.execute("""CREATE INDEX IF NOT EXISTS idx_task_events_stream
        ON task_events(task_id, id)""")


def initialize(path=DB):
    if is_postgres_url(path):
        from guanwei.storage.postgres_store import PostgresStore
        PostgresStore(str(path)).initialize_all_tables()
        return

    db_path = Path(path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(db_path)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS tasks (
            id TEXT PRIMARY KEY, state TEXT NOT NULL, messages TEXT NOT NULL,
            preview INTEGER NOT NULL, worker TEXT, result TEXT)""")
        db.execute("""CREATE INDEX IF NOT EXISTS tasks_queued
            ON tasks(state) WHERE state='queued'""")
        db.execute("""CREATE TABLE IF NOT EXISTS task_requests (
            request_key TEXT PRIMARY KEY NOT NULL,
            task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
            request_hash BLOB NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS task_owners (
            task_id TEXT PRIMARY KEY NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
            subject TEXT NOT NULL,
            request_key TEXT, request_hash BLOB,
            CHECK ((request_key IS NULL) = (request_hash IS NULL)),
            UNIQUE(subject, request_key))""")
        ensure_checkpoint_tables(db)


def initialize_all_tables(path=DB) -> None:
    """Create all task, checkpoint, monitoring, HITL action, memory, and security tables at startup."""
    pg_url = str(path) if is_postgres_url(path) else (get_database_url() if path == DB else None)
    if pg_url:
        from guanwei.storage.postgres_store import PostgresStore
        PostgresStore(pg_url).initialize_all_tables()
        if is_postgres_url(path):
            return

    db_path = Path(path)
    initialize(db_path)

    with closing(connect(db_path)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS security_audit (
            id INTEGER PRIMARY KEY, occurred_at REAL NOT NULL, actor TEXT NOT NULL,
            action TEXT NOT NULL, resource TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS security_submissions (
            actor TEXT NOT NULL, submitted_at REAL NOT NULL)""")
        db.execute("CREATE INDEX IF NOT EXISTS security_submissions_time ON security_submissions(submitted_at)")
        db.execute("CREATE INDEX IF NOT EXISTS security_submissions_actor ON security_submissions(actor)")
        db.execute("""CREATE TABLE IF NOT EXISTS security_model_usage (
            utc_day TEXT NOT NULL, actor TEXT NOT NULL, calls INTEGER NOT NULL,
            PRIMARY KEY(utc_day, actor))""")

    from guanwei.monitoring import store as monitor_store
    from guanwei.agent import actions as hitl_actions
    from guanwei.memory import long_term

    monitor_store.initialize(db_path)
    hitl_actions.initialize(db_path)
    long_term.initialize(db_path)
