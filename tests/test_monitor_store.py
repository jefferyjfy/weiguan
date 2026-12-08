import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from guanwei.monitoring import store
from guanwei.storage import database, task_store


@pytest.fixture
def path(tmp_path):
    path = tmp_path / "monitor.db"
    store.initialize(path)
    return path


def check(path, at, healthy, target="orders", *, live=False):
    store.record(path, target, healthy, f"probe {at}", failures=2, recoveries=2,
                 now=at, live_diagnosis=live)


def test_flapping_persistence_and_reopening(path):
    for at, healthy in enumerate([False, True, False, False, False, True, False, True]):
        check(path, at, healthy)
    store.initialize(path)
    current = store.snapshot(path)
    incident = current["incidents"][0]
    assert len(current["incidents"]) == len(current["events"]) == 1
    assert incident["opened_at"] == 3 and incident["evidence"] == "probe 3"
    assert incident["recovered_at"] is None
    assert current["targets"] == [{"target": "orders", "healthy": True, "evidence": "probe 7",
                                    "checked_at": 7, "consecutive_failures": 0, "consecutive_successes": 1,
                                    "open_incident_id": incident["id"]}]
    check(path, 8, True)
    check(path, 9, False)
    check(path, 10, False)
    reopened, closed = store.snapshot(path)["incidents"]
    assert reopened["id"] != closed["id"] and reopened["opened_at"] == 10
    assert closed["recovered_at"] == 8 and closed["recovery_evidence"] == "probe 8"
    assert closed["evidence"] == "probe 3" and closed["diagnosis_task_id"] is None
    assert [e["kind"] for e in store.snapshot(path)["events"]] == ["opened", "recovered", "opened"]


def test_delivery_retries_preserve_per_target_order(path):
    for at, healthy in enumerate([False, False, True, True, False, False]):
        check(path, at, healthy)
    for at in range(2):
        check(path, at, False, target="billing")
    batch = store.pending(path, now=10)
    assert [(e["target"], e["kind"], e["attempts"]) for e in batch] == [
        ("orders", "opened", 0), ("billing", "opened", 0)]
    first, independent = batch
    store.retry(path, first["id"], now=10)
    assert [e["id"] for e in store.pending(path, now=14)] == [independent["id"]]
    store.delivered(path, independent["id"], now=14)
    assert store.pending(path, now=15)[0]["attempts"] == 1
    store.delivered(path, first["id"], now=15)
    recovered, = store.pending(path, now=15)
    assert recovered["kind"] == "recovered" and recovered["incident_id"] == first["incident_id"]
    store.delivered(path, recovered["id"], now=16)
    reopened, = store.pending(path, now=16)
    assert reopened["kind"] == "opened" and reopened["incident_id"] != first["incident_id"]
    store.delivered(path, reopened["id"], now=17)
    assert store.pending(path, now=18) == []
    assert all(e["delivered_at"] is not None for e in store.snapshot(path)["events"])


def test_channel_changes_keep_original_incident_and_allow_new_channel_to_proceed(path):
    def observe(at, healthy, channel):
        store.record(path, "orders", healthy, f"probe {at}", failures=1, recoveries=1,
                     now=at, notification_channel=channel)

    observe(1, False, "feishu")
    store.initialize(path)
    observe(2, True, "log")
    observe(3, False, "log")
    log_open, = store.pending(path, 3, feishu_available=False)
    assert (log_open["kind"], log_open["notification_channel"]) == ("opened", "log")
    feishu_open, same_log_open = store.pending(path, 3)
    assert same_log_open == log_open
    assert (feishu_open["kind"], feishu_open["notification_channel"]) == ("opened", "feishu")
    store.delivered(path, log_open["id"], 4)
    assert not store.pending(path, 5, feishu_available=False)
    store.delivered(path, feishu_open["id"], 5)
    feishu_recovery, = store.pending(path, 6)
    assert feishu_recovery["notification_channel"] == "feishu"
    assert feishu_recovery["kind"] == "recovered" and feishu_recovery["incident_id"] == feishu_open["incident_id"]


def test_unknown_channel_rejected_before_observation(path):
    with pytest.raises(ValueError, match="notification channel"):
        store.record(path, "orders", False, "down", failures=1, recoveries=1,
                     now=1, notification_channel="email")
    assert not store.snapshot(path)["targets"]


def test_concurrent_failures_open_one_incident_and_diagnostic_task(path):
    database.initialize(path)
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(lambda _: check(path, 1, False, live=True), range(12)))
    check(path, 2, True, live=True)
    check(path, 3, True, live=True)
    state = store.snapshot(path)
    incident, = state["incidents"]
    assert [e["kind"] for e in state["events"]] == ["recovered", "opened"]
    with closing(database.connect(path)) as db:
        task_id, payload, preview = task_store.claim(db, "worker")
        assert task_store.claim(db, "worker") is None
    assert task_id == incident["diagnosis_task_id"] and preview == 0
    assert "orders" in json.loads(payload)["question"] and "probe 1" in json.loads(payload)["log"]


def test_failed_outbox_write_rolls_back_diagnostic_task_and_transition(path):
    database.initialize(path)
    check(path, 1, False, live=True)
    with closing(database.connect(path)) as db, db:
        db.execute("""CREATE TRIGGER fail_alert BEFORE INSERT ON monitor_events
                      BEGIN SELECT RAISE(ABORT, 'simulated failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="simulated failure"):
        check(path, 2, False, live=True)
    assert store.snapshot(path)["incidents"] == []
    assert store.snapshot(path)["targets"][0]["consecutive_failures"] == 1
    with closing(database.connect(path)) as db:
        assert task_store.claim(db, "worker") is None


def test_reminder_deadline_delivery_and_claim_races(path):
    for at in (1, 2):
        store.record(path, "orders", False, "unavailable", failures=2, recoveries=1,
                     now=at, notification_channel="feishu")
    opened, = store.pending(path, 99)
    incident_id = opened["incident_id"]
    assert store.enqueue_reminders(path, 99, 10) == 0
    store.delivered(path, opened["id"], 100)
    assert store.enqueue_reminders(path, 109, 10) == 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        inserted = list(pool.map(lambda _: store.enqueue_reminders(path, 110, 10), range(12)))
    assert sum(inserted) == 1
    reminder, = store.pending(path, 110)
    assert reminder["notification_channel"] == "feishu" and reminder["kind"] == "reminder"
    assert store.reminder_pending(path, reminder["id"])

    def claim(owner):
        try:
            return store.acknowledge(path, incident_id, owner, 111)["acknowledged_by"]
        except store.AckConflict:
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        owners = list(pool.map(claim, ["first", "second", "third", "fourth"]))
    winner, = (owner for owner in owners if owner)
    assert store.acknowledge(path, incident_id, winner, 112)["acknowledged_at"] == 111
    assert not store.reminder_pending(path, reminder["id"]) and not store.pending(path, 112)
    assert store.get_incident(path, incident_id)["acknowledged_by"] == winner
    assert store.get_incident(path, -1) is None and store.acknowledge(path, -1, "bob", 112) is None
    store.record(path, "orders", True, "ok", failures=1, recoveries=1, now=113)
    assert store.acknowledge(path, incident_id, winner, 114)["acknowledged_at"] == 111
    with pytest.raises(store.AckConflict, match=winner):
        store.acknowledge(path, incident_id, "another", 114)


def test_recovery_cancels_backoff_and_inflight_delivery_is_recorded(path):
    check(path, 1, False)
    check(path, 2, False)
    opened, = store.pending(path, 2)
    store.delivered(path, opened["id"], 3)
    assert store.enqueue_reminders(path, 8, 5) == 1
    reminder, = store.pending(path, 8)
    store.retry(path, reminder["id"], 8)
    check(path, 9, True)
    check(path, 10, True)
    store.retry(path, reminder["id"], 11)
    recovered, = store.pending(path, 11)
    assert recovered["kind"] == "recovered"
    assert not store.reminder_pending(path, reminder["id"])
    state = store.snapshot(path)["events"][1]
    assert state["cancelled_at"] == 10 and state["attempts"] == 1
    assert store.enqueue_reminders(path, 20, 5) == 0
    with pytest.raises(store.AckConflict, match="恢复"):
        store.acknowledge(path, opened["incident_id"], "operator", 11)

    # A sender which already handed the reminder to a transport can observe a late success.
    store.delivered(path, reminder["id"], 12)
    state = store.snapshot(path)["events"][1]
    assert state["cancelled_at"] is None and state["delivered_at"] == 12 and state["attempts"] == 2


@pytest.fixture
def legacy_monitor(tmp_path):
    path = tmp_path / "prior.db"
    with closing(database.connect(path)) as db:
        db.executescript("""
            CREATE TABLE monitor_targets (target TEXT PRIMARY KEY NOT NULL, healthy INTEGER NOT NULL,
                evidence TEXT NOT NULL, checked_at REAL NOT NULL, consecutive_failures INTEGER NOT NULL,
                consecutive_successes INTEGER NOT NULL);
            CREATE TABLE monitor_incidents (id INTEGER PRIMARY KEY, target TEXT NOT NULL REFERENCES monitor_targets(target),
                opened_at REAL NOT NULL, evidence TEXT NOT NULL, recovered_at REAL, recovery_evidence TEXT,
                diagnosis_task_id TEXT);
            CREATE UNIQUE INDEX monitor_one_open_incident ON monitor_incidents(target) WHERE recovered_at IS NULL;
            CREATE TABLE monitor_events (id INTEGER PRIMARY KEY, target TEXT NOT NULL REFERENCES monitor_targets(target),
                incident_id INTEGER NOT NULL REFERENCES monitor_incidents(id),
                kind TEXT NOT NULL CHECK (kind IN ('opened', 'recovered')),
                notification_channel TEXT NOT NULL CHECK (notification_channel IN ('log', 'feishu')),
                evidence TEXT NOT NULL, created_at REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt_at REAL NOT NULL, delivered_at REAL, UNIQUE (incident_id, kind));
            CREATE INDEX monitor_pending_by_target ON monitor_events(target, notification_channel, id) WHERE delivered_at IS NULL;
            CREATE INDEX monitor_pending_by_time ON monitor_events(next_attempt_at, id) WHERE delivered_at IS NULL;
            INSERT INTO monitor_targets VALUES('api', 0, 'down', 1000, 2, 0);
            INSERT INTO monitor_incidents VALUES(23, 'api', 1, 'prior down', 8, 'up', NULL);
            INSERT INTO monitor_incidents VALUES(43, 'api', 1000, 'down', NULL, NULL, 'existing-task');
            INSERT INTO monitor_events VALUES(17, 'api', 23, 'opened', 'feishu', 'prior down', 1, 1, 1, 2);
            INSERT INTO monitor_events VALUES(27, 'api', 23, 'recovered', 'feishu', 'up', 8, 1, 8, 9);
            INSERT INTO monitor_events VALUES(53, 'api', 43, 'opened', 'feishu', 'down', 1000, 3, 1040, NULL);
        """)
    return path


def test_migrate_legacy_database_keeps_ids_channel_history_and_backoff(legacy_monitor):
    path = legacy_monitor
    store.initialize(path)
    store.initialize(path)
    current = store.snapshot(path)
    assert [e["id"] for e in current["events"]] == [53, 27, 17]
    assert [e["delivered_at"] for e in current["events"]] == [None, 9, 2]
    assert store.get_incident(path, 43)["diagnosis_task_id"] == "existing-task"
    assert store.get_incident(path, 23)["recovery_evidence"] == "up"
    assert not store.pending(path, 1039) and store.pending(path, 1040)[0]["attempts"] == 3
    store.delivered(path, 53, 1050)
    assert store.enqueue_reminders(path, 1060, 10) == 1
    reminder, = store.pending(path, 1060)
    assert reminder["id"] > 53 and reminder["notification_channel"] == "feishu"
    with closing(database.connect(path)) as db:
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_migration_failure_rolls_back_ddl_and_existing_rows(legacy_monitor, monkeypatch):
    def block_drop(path):
        db = database.connect(path)
        db.set_authorizer(lambda action, table, *_: sqlite3.SQLITE_DENY
                          if action == sqlite3.SQLITE_DROP_TABLE and table == "monitor_events_v1" else sqlite3.SQLITE_OK)
        return db

    monkeypatch.setattr(store, "connect", block_drop)
    with pytest.raises(sqlite3.DatabaseError):
        store.initialize(legacy_monitor)
    with closing(database.connect(legacy_monitor)) as db:
        assert "acknowledged_at" not in {r[1] for r in db.execute("PRAGMA table_info(monitor_incidents)")}
        assert "cancelled_at" not in {r[1] for r in db.execute("PRAGMA table_info(monitor_events)")}
        assert db.execute("SELECT attempts FROM monitor_events WHERE id=53").fetchone() == (3,)
