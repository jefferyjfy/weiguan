import sqlite3
from contextlib import closing
from guanwei.config import DB

def connect(path=DB):
    db = sqlite3.connect(path, timeout=10)
    db.execute("PRAGMA foreign_keys=ON")
    return db

def initialize(path=DB):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(path)) as db, db:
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
