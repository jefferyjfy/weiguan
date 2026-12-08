import sqlite3
from contextlib import closing, nullcontext
from threading import Event
from unittest.mock import Mock

import pytest

from guanwei.storage import database, task_store
from guanwei.tasks import worker


@pytest.fixture
def task(tmp_path, monkeypatch):
    path = tmp_path / "tasks.db"
    database.initialize(path)
    task_id = task_store.enqueue("why?", "probe failed", False, path)
    monkeypatch.setattr(worker, "connect", lambda path: sqlite3.connect(path, timeout=0))
    monkeypatch.setattr(worker, "create_client", nullcontext)
    return path, task_id


@pytest.mark.parametrize("locked_during", ["claim", "finish"])
def test_worker_survives_writer_lock_without_repeating_model(task, monkeypatch, locked_during):
    path, task_id = task
    stop = Event()
    finish = task_store.finish

    def save_and_stop(*args):
        finish(*args)
        stop.set()

    monkeypatch.setattr(task_store, "finish", save_and_stop)
    with closing(database.connect(path)) as blocker:
        def diagnose(*args, **kwargs):
            if locked_during == "finish":
                blocker.execute("BEGIN IMMEDIATE")
            return {"answer": "done"}

        model = Mock(side_effect=diagnose)
        monkeypatch.setattr(worker, "run_agent", model)
        if locked_during == "claim":
            blocker.execute("BEGIN IMMEDIATE")

        def release_lock(_timeout):
            assert blocker.in_transaction
            blocker.rollback()
            return False

        pause = Mock(side_effect=release_lock)
        monkeypatch.setattr(stop, "wait", pause)
        worker.work("worker", stop, path)
        pause.assert_called_once()

    model.assert_called_once()
    assert task_store.lookup(task_id, path) == {
        "worker": "worker", "state": "done", "result": {"answer": "done"},
    }


def test_shutdown_while_save_is_locked_leaves_task_for_startup_recovery(task, monkeypatch):
    path, task_id = task
    stop = Event()
    with closing(database.connect(path)) as blocker:
        def diagnose(*args, **kwargs):
            blocker.execute("BEGIN IMMEDIATE")
            stop.set()
            return {"answer": "done"}

        monkeypatch.setattr(worker, "run_agent", diagnose)
        worker.work("worker", stop, path)
    assert task_store.lookup(task_id, path)["state"] == "running"
    task_store.recover_interrupted(path)
    assert task_store.lookup(task_id, path)["state"] == "failed"


def test_unrelated_database_error_is_propagated(task, monkeypatch):
    path, _ = task

    def missing_table(db, _name):
        db.execute("SELECT * FROM missing_table")

    monkeypatch.setattr(task_store, "claim", missing_table)
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        worker.work("worker", Event(), path)
