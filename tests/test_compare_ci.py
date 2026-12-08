import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from evals import compare_ci as compare


def response():
    return SimpleNamespace(
        status="completed", output_text="L2 failure", model="stub",
        usage=SimpleNamespace(input_tokens=12, output_tokens=3, total_tokens=15),
    )


class CompareTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(compare, "ROOT", self.root))
        self.enterContext(patch.object(compare, "DB", self.root / "usage.db"))
        self.client = self.enterContext(patch.object(compare, "create_client"))
        self.agent = self.enterContext(patch.object(compare, "run_agent"))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(redirect_stderr(io.StringIO()))
        with closing(sqlite3.connect(self.root / "inputs.sqlite")) as db, db:
            db.execute("CREATE TABLE cases(id INTEGER, repo TEXT, split TEXT, log TEXT)")
            db.executemany("INSERT INTO cases VALUES (?, 'example', ?, ?)", [
                (2, "test", "first\nERROR"),
                (3, "train", "bad"),
                (4, "test", "x" * (compare.MAX_CHARS + 1)),
            ])

    def test_dry_run_and_invalid_requests_never_open_client(self):
        self.assertEqual(compare.main(["--case", "2"]), 0)
        for args in (["--live"], ["--case", "2", "--li"],
                     ["--case", "3", "--live"], ["--case", "4", "--live"]):
            with self.assertRaises(SystemExit):
                compare.main(args)
        self.client.assert_not_called()
        self.assertFalse((self.root / "comparisons").exists())

    def test_paired_output_and_usage(self):
        create = self.client.return_value.__enter__.return_value.responses.create
        create.side_effect = [response(), response(), response()]

        def agent(client, model, question, log, *, ci):
            self.assertTrue(ci)
            self.assertEqual((question, log), (compare.QUESTION, "first\nERROR"))
            client.responses.create(model=model)
            return {"answer": client.responses.create(model=model).output_text}

        self.agent.side_effect = agent
        self.assertEqual(compare.main(["--case", "2", "--live"]), 0)
        saved = json.loads(next((self.root / "comparisons").glob("*.json")).read_text("utf8"))
        self.assertEqual(saved["agent"]["calls"], 2)
        self.assertEqual(saved["agent"]["usage"]["total_tokens"], 30)
        self.assertEqual(saved["direct"]["usage"]["total_tokens"], 15)
        self.assertEqual({call.kwargs["model"] for call in create.call_args_list}, {saved["model"]})
        direct = create.call_args_list[0].kwargs
        self.assertNotIn("search_logs", direct["instructions"])
        self.assertEqual(json.loads(direct["input"][0]["content"])["log"], "L1 first\nL2 ERROR")

    def test_failure_recorded_without_error_text_other_arm_still_runs(self):
        self.client.return_value.__enter__.return_value.responses.create.side_effect = OSError("PRIVATE")
        self.agent.return_value = {"answer": "OK"}
        self.assertEqual(compare.main(["--case", "2", "--live"]), 1)
        text = next((self.root / "comparisons").glob("*.json")).read_text("utf8")
        self.assertNotIn("PRIVATE", text)
        saved = json.loads(text)
        self.assertEqual(saved["direct"]["error"], "OSError")
        self.assertEqual(saved["direct"]["calls"], 1)
        self.assertEqual(saved["direct"]["usage_calls"], 0)
        self.assertEqual(saved["agent"]["answer"], "OK")
