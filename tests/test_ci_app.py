"""Check the CI task boundary without external inference or trained weights."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException
from pydantic import ValidationError

from guanwei.config import CI_FULL_TEXT_CHARS, MAX_CI_LOG_CHARS, MAX_CONTEXT_CHARS
from guanwei.interfaces import api
from guanwei.storage import database


class CIExampleTests(unittest.TestCase):
    def test_bundled_examples_are_ready_without_local_data(self):
        for case_id in ("5", "108", "144", "145", "159"):
            with self.subTest(case_id=case_id):
                data = api.ci_example(case_id)
                self.assertEqual(set(data), {"log"})
                self.assertTrue(data["log"].startswith("STEP "))
        self.assertGreater(len(api.ci_example("145")["log"]), CI_FULL_TEXT_CHARS)

    def test_only_canonical_demo_ids_are_accepted(self):
        for value in ("1", "108.0", "0108", "+108", "１０８", "144 OR 1=1"):
            with self.subTest(value=value), self.assertRaises(HTTPException) as caught:
                api.ci_example(value)
            self.assertEqual(caught.exception.status_code, 404)


class CITaskTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(temp) / "tasks.db"
        database.initialize(self.path)
        self.enterContext(patch.object(api, "DB", self.path))
        self.factory = self.enterContext(patch("guanwei.tasks.worker.create_client"))
        self.create = self.factory.return_value.__enter__.return_value.responses.create
        # Trim one character for an exact fit. The raw log fits in either case.
        overhead = len("L1 \nL2 context\nL3 ERROR F401")
        self.log = "x" * (CI_FULL_TEXT_CHARS + 1 - overhead) + "\ncontext\nERROR F401"
        self.evidence = [
            {"line": 2, "text": "context", "score": None},
            {"line": 3, "text": "ERROR F401", "score": 0.8},
        ]
        self.rank = self.enterContext(patch(
            "guanwei.retrieval.ci_ranker.select_evidence", return_value=self.evidence,
        ))

    @staticmethod
    def answer(text="L3 F401"):
        return SimpleNamespace(status="completed", output=[], output_text=text, model="fake")

    @staticmethod
    def search(query):
        call = SimpleNamespace(type="function_call", name="search_logs",
                               arguments=json.dumps({"query": query}), call_id=query)
        return SimpleNamespace(status="completed", output=[call])

    def process_one(self, preview, route="ranked"):
        task = api.TaskInput(question="why?", log=self.log, preview=preview, ci=True,
                             diff="reference answer")
        task_id = api.submit(task)["task_id"]
        with closing(database.connect(self.path)) as db:
            payload, = db.execute("SELECT messages FROM tasks WHERE id=?", (task_id,)).fetchone()
        self.assertEqual(json.loads(payload), {"question": "why?", "log": self.log, "ci": True})
        stop = Mock()
        stop.is_set.side_effect = [False, True]
        api.work("ci-test", stop)
        task = api.lookup(task_id)
        self.assertEqual(task["state"], "done", task)
        result = task["result"]
        self.assertEqual(result["ci_route"], route)
        self.assertEqual(result["model_calls"], self.create.call_count)
        if route == "ranked":
            self.rank.assert_called_once_with(self.log)
            self.assertEqual(result["ci_evidence"], self.evidence)
        else:
            self.rank.assert_not_called()
            self.assertEqual(result["ci_evidence"], [
                {"line": i, "text": text, "score": None}
                for i, text in enumerate(self.log.splitlines(), 1)
            ])
        return result

    def test_ci_log_limit_is_opt_in(self):
        long_log = "x" * (MAX_CONTEXT_CHARS + 1)
        with self.assertRaises(HTTPException):
            api.submit(api.TaskInput(question="q", log=long_log))
        api.submit(api.TaskInput(question="q", log=long_log, ci=True))
        with self.assertRaises(ValidationError):
            api.TaskInput(question="q", log="x" * (MAX_CI_LOG_CHARS + 1), ci=True)
        with self.assertRaises(ValidationError):
            api.TaskInput(question=long_log, log="x", ci=True)
        with self.assertRaises(HTTPException):
            api.submit(api.TaskInput(question="q", log=" ", ci=True))

    def test_preview_one_character_over_limit_only_uses_local_ranker(self):
        with patch("guanwei.tasks.worker.retrieve_with_trace") as cards:
            result = self.process_one(preview=True)
        self.factory.assert_not_called()
        cards.assert_not_called()
        self.assertTrue(result["preview"])

    def test_preview_at_limit_shows_full_log_without_model(self):
        self.log = self.log[1:]
        result = self.process_one(preview=True, route="full")
        self.factory.assert_not_called()
        self.assertTrue(result["preview"])

    def test_short_log_sends_complete_long_line_once_without_tools(self):
        self.log = "STEP test\n\n" + "R" * 717 + " expected=740 actual=470"
        self.create.return_value = self.answer("L3 expected=740 actual=470")
        result = self.process_one(preview=False, route="full")
        self.create.assert_called_once()
        request = self.create.call_args.kwargs
        self.assertFalse(request.get("tools"))
        self.assertNotIn("search_logs", request["instructions"])
        self.assertEqual(json.loads(request["input"][0]["content"]), {
            "question": "why?", "log": "L1 STEP test\nL2 \nL3 " + self.log.splitlines()[2],
        })
        self.assertEqual(result["tool_calls"], [])

    def test_long_log_can_finish_from_initial_evidence(self):
        self.create.return_value = self.answer()
        result = self.process_one(preview=False)
        self.create.assert_called_once()
        self.assertEqual(self.create.call_args.kwargs["tool_choice"], "auto")
        self.assertEqual(result["tool_calls"], [])
        self.assertEqual(result["answer"], "L3 F401")

    def test_long_log_can_finish_after_one_search(self):
        self.create.side_effect = [self.search("F401"), self.answer()]
        with patch("guanwei.agent.orchestrator.retrieve_with_trace") as cards:
            result = self.process_one(preview=False)
        cards.assert_not_called()
        first, second = self.create.call_args_list
        self.assertEqual(first.kwargs["tool_choice"], "auto")
        self.assertEqual(second.kwargs["tool_choice"], "auto")
        content = json.loads(first.kwargs["input"][0]["content"])
        self.assertEqual(content, {"question": "why?", "ci_evidence": [
            {"line": 2, "text": "context"}, {"line": 3, "text": "ERROR F401"},
        ]})
        hits = json.loads(second.kwargs["input"][-1]["output"])
        self.assertNotIn("runbooks", hits)
        self.assertEqual(hits["hits"][0]["line"], 3)
        self.assertEqual(result["answer"], "L3 F401")

    def test_long_log_fourth_turn_cannot_search(self):
        queries = ["F401", "context", "missing"]
        self.create.side_effect = [self.search(q) for q in queries] + [
            self.answer("L3 shows F401 but the affected filename is missing.")
        ]
        result = self.process_one(preview=False)
        self.assertEqual([c.kwargs["tool_choice"] for c in self.create.call_args_list],
                         ["auto", "auto", "auto", "none"])
        self.assertEqual([c["query"] for c in result["tool_calls"]], queries)
        self.assertEqual(result["tool_calls"][-1]["hits"], [])


if __name__ == "__main__":
    unittest.main()
