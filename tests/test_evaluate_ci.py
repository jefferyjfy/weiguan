import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path

from evals import evaluate_ci as evaluation


class RuntimeEvaluationTests(unittest.TestCase):
    def test_multiple_labels_and_misses_contribute_to_macro_averages(self):
        pairs = [([10, 20, 30], {20, 30, 40}), ([1, 2, 3, 4, 5, 6], {6}), ([], {8})]
        metrics = evaluation.ranking_metrics(pairs)
        self.assertEqual(metrics["hit_at_1"], 0)
        self.assertAlmostEqual(metrics["hit_at_5"], 1 / 3)
        self.assertAlmostEqual(metrics["mrr_at_5"], (1 / 2) / 3)
        self.assertAlmostEqual(metrics["recall_at_5"], (2 / 3) / 3)

    def test_route_counts_distinguish_truncated_lines_from_fully_visible_lines(self):
        cases = [(1, "demo/a", "STEP build\nValueError: bad", [2]),
                 (2, "demo/b", "STEP build\n" + "a" * 7000 + " ValueError: bad", [2])]
        report = evaluation.evaluate(cases)
        self.assertEqual(report["weights_sha256"], hashlib.sha256(evaluation.MODEL.read_bytes()).hexdigest())
        self.assertEqual(report["anchor_ranking"]["shipped"]["hit_at_1"], 1)
        routes = report["initial_context_by_route"]
        self.assertEqual(routes["full"]["cases"], 1)
        self.assertEqual(routes["full"]["mean_complete_line_recall"], 1)
        self.assertEqual(routes["ranked"]["cases_with_labelled_line"], 1)
        self.assertEqual(routes["ranked"]["mean_complete_line_recall"], 0)

    def test_only_held_out_cases_are_scored_and_ownership_overlap_is_rejected(self):
        fixtures = json.loads(evaluation.FIXTURES.read_text(encoding="utf-8"))
        cases = evaluation.held_out_cases(fixtures)
        self.assertEqual({r[0] for r in cases}, {f["id"] for f in fixtures if f["split"] == "test"})
        test_case = next(f for f in fixtures if f["split"] == "test")
        train_case = next(f for f in fixtures if f["split"] == "train")
        train_case["repo"] = test_case["repo"]
        with self.assertRaises(ValueError):
            evaluation.held_out_cases(fixtures)

    def test_evidence_must_refer_to_a_candidate_line(self):
        for evidence in ([], [True], [1], [3]):
            with self.subTest(evidence=evidence), self.assertRaises(ValueError):
                evaluation.evaluate([(1, "demo/a", "STEP build\nEXIT", evidence)])

    def test_database_cli_joins_only_test_ids_and_rejects_invalid_splits_or_labels(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        database, labels = root / "cases.sqlite", root / "a.json"
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("CREATE TABLE cases(id INTEGER, repo TEXT, split TEXT, log TEXT)")
            db.executemany("INSERT INTO cases VALUES (?, ?, ?, ?)", [
                (1, "train/a", "train", "ignore"), (2, "demo/b", "test", "ok\nValueError")])
        labels.write_text('{"1": {}, "2": {"lines": [2]}}', encoding="utf-8")
        args = ["--database", str(database), "--labels-dir", str(root)]
        output = io.StringIO()
        with redirect_stdout(output):
            evaluation.main(args)
        report = json.loads(output.getvalue())
        self.assertEqual(report["test_cases"], 1)
        self.assertEqual(report["details"][0]["id"], 2)
        self.assertEqual(report["source"], {"database": str(database), "labels_dir": str(root)})
        (root / "b.json").write_text('{"2": {"lines": [2]}}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Duplicate test label"):
            evaluation.database_cases(database, root)
        (root / "b.json").unlink()
        labels.write_text('{}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Missing test labels"):
            evaluation.database_cases(database, root)
        labels.write_text('{"2": {}, "2": {}}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Duplicate JSON key"):
            evaluation.database_cases(database, root)
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("UPDATE cases SET repo='demo/a' WHERE id=1")
        with self.assertRaisesRegex(ValueError, "owner"):
            evaluation.database_cases(database, root)

    def test_database_options_are_paired_and_exclusive(self):
        for args in (["--source", "cases.json", "--database", "db", "--labels-dir", "labels"],
                     ["--database", "db"], ["--labels-dir", "labels"]):
            with self.subTest(args=args), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                evaluation.main(args)
