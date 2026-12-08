from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import sqlite3
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from guanwei.interfaces import api
from guanwei.security.access import AccessPolicy
from guanwei.storage import database, task_store


@pytest.fixture
def task_db(tmp_path, monkeypatch):
    path = tmp_path / "tasks.db"
    database.initialize(path)
    monkeypatch.setattr(api, "DB", path)
    return path


def test_concurrent_retries_create_one_claimable_task(task_db):
    # Each wave starts eight writers on separate SQLite connections.
    barrier = Barrier(8, timeout=10)

    def submit(_):
        barrier.wait()
        return task_store.enqueue("why?", "build failed", False, task_db, idempotency_key="op-1")

    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(submit, range(32)))
    assert len(set(ids)) == 1
    with closing(database.connect(task_db)) as db:
        assert task_store.claim(db, "worker-1")[0] == ids[0]
        assert task_store.claim(db, "worker-2") is None
        task_store.finish(db, ids[0], "done", {"answer": "saved"})
    assert task_store.enqueue("why?", "build failed", False, task_db, idempotency_key="op-1") == ids[0]
    assert task_store.lookup(ids[0], task_db)["state"] == "done"


def test_concurrent_different_inputs_cannot_share_a_key(task_db):
    barrier = Barrier(2, timeout=10)

    def submit(log):
        barrier.wait()
        try:
            return task_store.enqueue("why?", log, False, task_db, idempotency_key="op-2")
        except task_store.IdempotencyConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        ids = list(pool.map(submit, ("log one", "log two")))
    assert ids.count(None) == 1
    with closing(database.connect(task_db)) as db:
        assert db.execute("SELECT count(*) FROM tasks").fetchone() == (1,)


def test_http_replays_conflicts_and_optional_header(task_db, monkeypatch):
    # Do not start the lifespan workers; keep all four submissions queued.
    monkeypatch.setattr(api.app.state, "access_policy", AccessPolicy(), raising=False)
    body = {"question": "why?", "log": "L1 timeout"}
    headers = {"Idempotency-Key": "operation-42"}
    with closing(TestClient(api.app)) as client:
        first = client.post("/tasks", json=body, headers=headers)
        assert first.status_code == 202
        replay = client.post("/tasks", json={**body, "ci": False, "preview": True}, headers=headers)
        assert replay.status_code == 202
        assert first.json() == replay.json()
        for changed in ({"question": "other"}, {"log": "other"}, {"preview": False}, {"ci": True}):
            conflict = client.post("/tasks", json={**body, **changed}, headers=headers)
            assert conflict.status_code == 409
        for value in ("", "contains space", "x" * 129):
            assert client.post("/tasks", json=body, headers={"Idempotency-Key": value}).status_code == 422
        different_key = client.post("/tasks", json=body, headers={"Idempotency-Key": "operation-43"})
        unkeyed = [client.post("/tasks", json=body) for _ in range(2)]
        successes = [first, different_key, *unkeyed]
        assert all(response.status_code == 202 for response in successes)
        assert len({response.json()["task_id"] for response in successes}) == 4
        with closing(database.connect(task_db)) as db:
            assert db.execute("SELECT count(*) FROM tasks").fetchone() == (4,)


def test_interrupted_key_write_rolls_back_task_insertion(task_db):
    with closing(database.connect(task_db)) as db, db:
        db.execute("""CREATE TRIGGER fail_key_insert BEFORE INSERT ON task_requests
                      BEGIN SELECT RAISE(ABORT, 'simulated failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="simulated failure"):
        task_store.enqueue("q", "log", True, task_db, idempotency_key="retry")
    with closing(database.connect(task_db)) as db, db:
        assert db.execute("SELECT count(*) FROM tasks").fetchone() == (0,)
        db.execute("DROP TRIGGER fail_key_insert")
    task_id = task_store.enqueue("q", "log", True, task_db, idempotency_key="retry")
    assert task_store.lookup(task_id, task_db)["state"] == "queued"


def test_initialize_existing_queue_keeps_old_tasks(tmp_path):
    path = tmp_path / "legacy.db"
    with closing(database.connect(path)) as db, db:
        db.execute("""CREATE TABLE tasks (
            id TEXT PRIMARY KEY, state TEXT NOT NULL, messages TEXT NOT NULL,
            preview INTEGER NOT NULL, worker TEXT, result TEXT)""")
        db.execute("INSERT INTO tasks VALUES ('legacy', 'queued', '[]', 1, NULL, NULL)")
    database.initialize(path)
    task_id = task_store.enqueue("q", "log", True, path, idempotency_key="persist")
    database.initialize(path)
    assert task_store.enqueue("q", "log", True, path, idempotency_key="persist") == task_id
    with closing(database.connect(path)) as db:
        assert task_store.claim(db, "worker-1")[0] == "legacy"
        assert task_store.claim(db, "worker-1")[0] == task_id
