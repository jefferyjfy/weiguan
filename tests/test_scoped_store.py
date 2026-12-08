import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256

import pytest

from guanwei.monitoring import store
from guanwei.security import audit
from guanwei.storage import database, task_store


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "app.db"
    database.initialize(path)
    return path


def test_legacy_local_and_concurrent_user_keys_are_independent(db_path):
    log = "password=example-a"
    old_payload = '{"log":"password=example-a","question":"why"}'
    with closing(database.connect(db_path)) as db, db:
        db.execute("INSERT INTO tasks VALUES ('old', 'queued', ?, 1, NULL, NULL)", (old_payload,))
        db.execute("INSERT INTO task_requests VALUES ('same', 'old', ?)",
                   (sha256(b"1" + old_payload.encode("ascii")).digest(),))
    database.initialize(db_path)

    def submit(subject):
        return task_store.enqueue("why", log, True, db_path, subject=subject, idempotency_key="same")

    subjects = [None, "alice", "bob"] * 4
    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(submit, subjects))
    assert len(set(ids)) == 3 and ids[::3] == ["old"] * 4
    assert len(set(ids[1::3])) == len(set(ids[2::3])) == 1
    for subject, task_id in zip(subjects, ids):
        assert task_store.task_access(task_id, db_path) == (subject, None)
    with pytest.raises(task_store.IdempotencyConflict):
        task_store.enqueue("why", "password=example-b", True, db_path, subject="alice", idempotency_key="same")
    with closing(database.connect(db_path)) as db:
        assert task_store.task_actor(db, "old") == "local"
        assert task_store.task_actor(db, ids[1]) == "alice"
        assert "example-a" not in db.execute("SELECT messages FROM tasks WHERE id=?", (ids[1],)).fetchone()[0]
        assert db.execute("SELECT COUNT(*) FROM security_audit WHERE action='task.submit'").fetchone() == (2,)
    assert task_store.task_access("missing", db_path) is None


def test_legacy_payload_claim_and_result_outputs_are_scrubbed(db_path):
    raw = "Authorization: Bearer sample-credential"
    with closing(database.connect(db_path)) as db, db:
        db.execute("INSERT INTO tasks VALUES ('legacy', 'queued', ?, 0, NULL, ?)",
                   (json.dumps([{"role": "user", "content": raw}]), json.dumps({"answer": raw})))
        assert "sample-credential" not in task_store.claim(db, "worker")[1]
        assert "sample-credential" not in task_store.lookup("legacy", db_path)["result"]["answer"]
        task_store.finish(db, "legacy", "done", {"answer": raw})
        assert "sample-credential" not in db.execute("SELECT result FROM tasks").fetchone()[0]


def test_scoped_monitors_filter_before_limit_and_monitor_actor(db_path):
    store.initialize(db_path)
    store.record(db_path, "orders", False, "password=example-a", failures=1, recoveries=1, now=1, live_diagnosis=True)
    for target in ("search", "billing"):
        store.record(db_path, target, False, "down", failures=1, recoveries=1, now=2)
    assert all(not values for values in store.snapshot(db_path, targets=[]).values())
    one = store.snapshot(db_path, 1, targets={"orders"})
    for rows in one.values():
        assert [row["target"] for row in rows] == ["orders"] and "example-a" not in rows[0]["evidence"]
    incident = one["incidents"][0]
    task_id = incident["diagnosis_task_id"]
    assert task_store.task_access(task_id, db_path) == (None, "orders")
    with closing(database.connect(db_path)) as db, db:
        assert task_store.task_actor(db, task_id) == "monitor:orders"
        assert "example-a" not in db.execute("SELECT messages FROM tasks WHERE id=?", (task_id,)).fetchone()[0]
        # Existing rows remain readable through the same redaction boundary.
        db.execute("UPDATE monitor_incidents SET evidence='password=old-secret' WHERE id=?", (incident["id"],))
    assert "old-secret" not in store.get_incident(db_path, incident["id"])["evidence"]
    assert "old-secret" not in store.snapshot(db_path, 1, targets={"orders"})["incidents"][0]["evidence"]
    store.delivered(db_path, one["events"][0]["id"], 3)
    assert store.enqueue_reminders(db_path, 4, 1) == 1
    with closing(database.connect(db_path)) as db:
        assert "old-secret" not in db.execute("SELECT evidence FROM monitor_events WHERE kind='reminder'").fetchone()[0]


def test_mutation_and_audit_commit_once_or_roll_back(db_path, monkeypatch):
    store.initialize(db_path)
    store.record(db_path, "orders", False, "down", failures=1, recoveries=1, now=1, notification_channel="feishu")
    event, = store.pending(db_path, 2)
    incident = event["incident_id"]
    def fail(*_):
        raise RuntimeError("audit unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(audit, "record_db", fail)
        with pytest.raises(RuntimeError):
            task_store.enqueue("q", "log", True, db_path, subject="alice", idempotency_key="same")
        with pytest.raises(RuntimeError):
            store.acknowledge(db_path, incident, "alice", 3, actor="alice")
        with pytest.raises(RuntimeError):
            store.delivered(db_path, event["id"], 3)
    assert store.pending(db_path, 4) and store.get_incident(db_path, incident)["acknowledged_by"] is None
    with closing(database.connect(db_path)) as db:
        assert db.execute("SELECT COUNT(*) FROM tasks").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM task_owners").fetchone() == (0,)
    for now in (5, 6):
        store.acknowledge(db_path, incident, "alice", now, actor="alice")
        store.delivered(db_path, event["id"], now, destination_tag="aabbcc012345")
    with closing(database.connect(db_path)) as db:
        assert db.execute("SELECT actor,action,resource FROM security_audit ORDER BY id").fetchall() == [
            ("alice", "incident.ack", str(incident)),
            ("system:monitor", "notify.feishu", f"orders/event/{event['id']}/destination/aabbcc012345"),
        ]
