"""Offline regression checks for the extracted runtime, queue and API."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from importlib.util import find_spec
import os
import time
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch


from guanwei.agent.orchestrator import run_agent
from guanwei.interfaces import api
from guanwei.storage import database, task_store
from guanwei.config import get_worker_count
from guanwei.tasks.lifecycle import task_workers


class WorkerConfigTests(unittest.TestCase):
    def test_default_override_and_invalid_configuration(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(get_worker_count(), 10)
        for raw in ("1", "5", "10", "64"):
            with patch.dict(os.environ, {"AGENT_WORKER_COUNT": raw}):
                self.assertEqual(get_worker_count(), int(raw))
        for raw in ("", "0", "-1", "65", "abc", "2.5"):
            with patch.dict(os.environ, {"AGENT_WORKER_COUNT": raw}):
                with self.assertRaises(ValueError):
                    get_worker_count()

    def test_ten_workers_process_preview_tasks_and_stop(self):
        from threading import Thread
        created = []

        def make_thread(*args, **kwargs):
            thread = Thread(*args, **kwargs)
            created.append(thread)
            return thread

        async def exercise(path):
            database.initialize(path)
            ids = [task_store.enqueue("q", "502 upstream", True, path) for _ in range(30)]
            async with task_workers(path):
                self.assertEqual(len(created), 10)
                self.assertTrue(all(thread.is_alive() for thread in created))
                for _ in range(750):
                    if all(task_store.lookup(i, path)["state"] == "done" for i in ids):
                        break
                    time.sleep(.02)
                self.assertTrue(all(task_store.lookup(i, path)["state"] == "done" for i in ids))
                preview = task_store.lookup(ids[0], path)["result"]
                self.assertEqual(preview["bm25_preview"][0]["id"], "HTTP-01")
                self.assertEqual(preview["runbooks"][0]["id"], "HTTP-01")
                if find_spec("chromadb"):
                    self.assertEqual(preview["retrieval"]["chroma_ids"], ["HTTP-01"])
            self.assertTrue(all(not thread.is_alive() for thread in created))

        with tempfile.TemporaryDirectory() as temp, patch.dict(
            os.environ, {"AGENT_WORKER_COUNT": "10"}
        ), patch("guanwei.tasks.lifecycle.Thread", side_effect=make_thread):
            # The lifecycle only performs synchronous thread operations around
            # its yield; drive it without a Windows event-loop socketpair.
            coroutine = exercise(Path(temp) / "tasks.db")
            try:
                with self.assertRaises(StopIteration):
                    coroutine.send(None)
            finally:
                coroutine.close()


class RuntimeTests(unittest.TestCase):
    def test_zero_vector_skips_chroma(self):
        from guanwei.retrieval.runbooks import retrieve_with_trace
        result = retrieve_with_trace("timeout", hybrid=True)
        self.assertEqual(result["retrieval"]["chroma_status"], "zero_vector")
        self.assertEqual(result["runbooks"], [])

    def test_tool_result_returns_to_model(self):
        call = SimpleNamespace(type="function_call", name="search_logs",
                               arguments='{"query":"ERROR"}', call_id="call-1")
        client = Mock()
        client.responses.create.side_effect = [
            SimpleNamespace(status="completed", output=[call]),
            SimpleNamespace(status="completed", output=[], output_text="L2: timeout", model="test"),
        ]
        result = run_agent(client, "test", "Why failed?", "INFO dns\nERROR timeout mysql")
        if find_spec("chromadb"):
            self.assertEqual(result["tool_calls"][0]["retrieval"]["chroma_ids"], ["DB-01"])
        self.assertEqual(result["tool_calls"][0]["hits"][0]["line"], 2)
        history = client.responses.create.call_args.kwargs["input"]
        self.assertEqual(history[-1]["call_id"], "call-1")
        self.assertIn("ERROR timeout", history[-1]["output"])
        self.assertEqual(json.loads(history[-1]["output"])["runbooks"][0]["id"], "DB-01")

    def test_unknown_tool_is_rejected(self):
        client = Mock()
        client.responses.create.return_value = SimpleNamespace(
            status="completed", output=[SimpleNamespace(type="function_call", name="shell")]
        )
        with self.assertRaises(ValueError):
            run_agent(client, "test", "question", "log")


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "tasks.db"
        database.initialize(self.path)

    def tearDown(self):
        self.temp.cleanup()

    def test_two_workers_claim_each_task_once(self):
        expected = {task_store.enqueue("q", "log", True, self.path) for _ in range(30)}

        def consume(name):
            ids = []
            with closing(database.connect(self.path)) as db:
                while (task := task_store.claim(db, name)) is not None:
                    ids.append(task[0])
                    task_store.finish(db, task[0], "done", {"ok": True})
            return ids

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(consume, ["one", "two"]))
        claimed = results[0] + results[1]
        self.assertEqual(len(claimed), 30)
        self.assertEqual(set(claimed), expected)

    def test_recovery_preserves_queued_and_done(self):
        running = task_store.enqueue("q", "log", False, self.path)
        with closing(database.connect(self.path)) as db:
            task_store.claim(db, "one")
        queued = task_store.enqueue("q", "log", False, self.path)
        done = task_store.enqueue("q", "log", False, self.path)
        with closing(database.connect(self.path)) as db:
            task_store.finish(db, done, "done", {"answer": "saved"})
        task_store.recover_interrupted(self.path)
        self.assertEqual(task_store.lookup(running, self.path)["state"], "failed")
        self.assertEqual(task_store.lookup(queued, self.path)["state"], "queued")
        self.assertEqual(task_store.lookup(done, self.path)["result"], {"answer": "saved"})

    def test_legacy_payload_and_model_failure(self):
        from threading import Event, Thread
        import time
        from guanwei.tasks import worker
        with closing(database.connect(self.path)) as db, db:
            db.execute("INSERT INTO tasks VALUES (?, 'queued', ?, 0, NULL, NULL)",
                       ("legacy", json.dumps([{"role": "user", "content": "old task"}])))
        with patch.object(worker, "create_client"), patch.object(
            worker, "call_model", side_effect=RuntimeError("test failure")
        ) as model:
            stop = Event()
            thread = Thread(target=worker.work, args=("test", stop, self.path))
            thread.start()
            try:
                for _ in range(100):
                    result = task_store.lookup("legacy", self.path)
                    if result["state"] == "failed":
                        break
                    time.sleep(.02)
                self.assertEqual(result["result"], {"error": "RuntimeError"})
                model.assert_called_once()
            finally:
                stop.set()
                thread.join()


    def test_submit_worker_lookup_with_model_stub(self):
        from threading import Event, Thread
        from fastapi import HTTPException
        from pydantic import ValidationError
        with patch.object(api, "DB", self.path), patch(
            "guanwei.tasks.worker.create_client"
        ) as factory:
            client = factory.return_value.__enter__.return_value
            call = SimpleNamespace(type="function_call", name="search_logs",
                                   arguments='{"query":"ERROR"}', call_id="c1")
            client.responses.create.side_effect = [
                SimpleNamespace(status="completed", output=[call]),
                SimpleNamespace(status="completed", output=[], output_text="L1 error", model="fake"),
            ]
            with self.assertRaises(ValidationError):
                api.TaskInput(question="", log="x")
            with self.assertRaises(HTTPException) as error:
                api.lookup("missing")
            self.assertEqual(error.exception.status_code, 404)
            task_id = api.submit(api.TaskInput(question="Why?", log="ERROR test", preview=False))["task_id"]
            stop = Event()
            completed = Event()
            finish = task_store.finish

            def finish_and_notify(*args):
                finish(*args)
                completed.set()

            thread = Thread(target=api.work, args=("test-worker", stop))
            with patch.object(task_store, "finish", side_effect=finish_and_notify):
                thread.start()
                try:
                    self.assertTrue(completed.wait(30), "Worker did not finish the test task")
                finally:
                    stop.set()
                    thread.join()
            result = api.lookup(task_id)
            self.assertEqual(result["state"], "done")
            self.assertEqual(result["result"]["tool_calls"][0]["hits"][0]["line"], 1)
            self.assertIn("202", api.app.openapi()["paths"]["/tasks"]["post"]["responses"])


if __name__ == "__main__":
    unittest.main()
