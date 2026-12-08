"""Record action metadata alongside application state; inspect locally as an operator."""
import argparse
import json
import sqlite3
from contextlib import closing
from time import time

from guanwei.config import DB
from guanwei.storage.database import connect


def ensure(db):
    db.execute("""CREATE TABLE IF NOT EXISTS security_audit (
        id INTEGER PRIMARY KEY, occurred_at REAL NOT NULL, actor TEXT NOT NULL,
        action TEXT NOT NULL, resource TEXT NOT NULL)""")


def record_db(db, actor, action, resource):
    """Use the caller's transaction. Only stable identifiers belong in these fields."""
    ensure(db)
    db.execute("INSERT INTO security_audit(occurred_at,actor,action,resource) VALUES (?,?,?,?)",
               (time(), actor, action, resource))


def record(path, actor, action, resource):
    with closing(connect(path)) as db, db:
        record_db(db, actor, action, resource)


def main():
    parser = argparse.ArgumentParser(description="Show recent audit records in the local task database.")
    parser.add_argument("--last", type=int, default=20, help="number of recent records (1-1000)")
    options = parser.parse_args()
    if not 1 <= options.last <= 1000:
        parser.error("--last must be between 1 and 1000")
    if not DB.exists():
        return
    with closing(sqlite3.connect(DB.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='security_audit'").fetchone():
            for row in db.execute("SELECT * FROM security_audit ORDER BY id DESC LIMIT ?", (options.last,)):
                print(json.dumps(dict(row), ensure_ascii=False))


if __name__ == "__main__":
    main()
