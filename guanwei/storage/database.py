import sqlite3
from contextlib import closing
from guanwei.config import DB

def connect(path=DB):
    return sqlite3.connect(path, timeout=10)

def initialize(path=DB):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(path)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS tasks (
            id TEXT PRIMARY KEY, state TEXT NOT NULL, messages TEXT NOT NULL,
            preview INTEGER NOT NULL, worker TEXT, result TEXT)""")
