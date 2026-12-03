"""Offline checks for the saved model, label isolation and original line numbers."""
import json
import unittest

from evals.prepare_ci import clean
from evals.train_ci import training_data
from guanwei.retrieval.ci_ranker import MODEL, NAMES, ranked, select_evidence


class RankerTests(unittest.TestCase):
    def test_steps_and_blank_lines(self):
        log, headers = clean([
            {"step_name": "a", "log": "\x1b[31mone\x1b[0m\n\n"},
            {"step_name": "b", "log": "two\n\n"},
        ])
        self.assertEqual(headers, [1, 4])
        self.assertEqual(log.splitlines(), ["STEP a", "one", "", "STEP b", "two", ""])

    def test_held_out_rows_not_used_in_fit(self):
        rows = [(1, "a/b", "train", "ok\nsome.py:42: F401\n"),
                (2, "c/d", "test", "never read")]
        X, y, w = training_data(rows, {1: {"lines": [2]}})
        self.assertEqual(y, [1, 0])
        self.assertEqual(w, [1, 1])
        self.assertEqual(len(X[0]), len(NAMES))

    def test_saved_model_and_duplicate_evidence(self):
        lines = ["STEP unit", *["Collecting package"]*30, "tests/example.py:21: ValueError",
                 "##[error]Process completed with exit code 1."]
        model = json.loads(MODEL.read_text("utf-8"))
        self.assertEqual(ranked(lines, model)[0][1], 32)
        selected = select_evidence("\n".join(lines))
        self.assertEqual(sum(row["score"] is not None for row in selected), 3)
        self.assertEqual(selected[0]["line"], 1)
        self.assertTrue(all(r["text"] == lines[r["line"]-1] for r in selected))
        self.assertEqual(select_evidence(""), [])
