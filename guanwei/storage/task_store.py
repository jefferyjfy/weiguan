import json
from contextlib import closing
from uuid import uuid4
from guanwei.config import DB
from guanwei.storage.database import connect

def recover_interrupted(path=DB):
    """Single-server startup only. Mark abandoned running tasks as failed."""
    with closing(connect(path)) as db, db:
        db.execute("UPDATE tasks SET state='failed', result=? WHERE state='running'",
                   (json.dumps({"error": "Server interrupted"}),))

def enqueue(question, log, preview, path=DB, *, ci=False):
    task_id = uuid4().hex
    payload = {"question": question, "log": log}
    if ci:
        payload["ci"] = True
    with closing(connect(path)) as db, db:
        db.execute("INSERT INTO tasks(id,state,messages,preview) VALUES (?,'queued',?,?)",
                   (task_id, json.dumps(payload), preview))
    return task_id

def claim(db, worker):
    with db:
        return db.execute("""
            UPDATE tasks SET state='running', worker=?
            WHERE id=(SELECT id FROM tasks WHERE state='queued' ORDER BY rowid LIMIT 1)
            RETURNING id, messages, preview
        """, (worker,)).fetchone()

def finish(db, task_id, state, result):
    with db:
        db.execute("UPDATE tasks SET state=?, result=? WHERE id=?",
                   (state, json.dumps(result), task_id))

def lookup(task_id, path=DB):
    with closing(connect(path)) as db:
        row = db.execute("SELECT state,worker,result FROM tasks WHERE id=?", (task_id,)).fetchone()
    if row is None:
        return None
    return {"state": row[0], "worker": row[1], "result": json.loads(row[2]) if row[2] else None}
