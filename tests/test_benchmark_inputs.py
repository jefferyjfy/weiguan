import json
import sqlite3
from contextlib import closing

import pytest

from evals.benchmark_inputs import database_cases, source_cases
from evals.evaluate_ci import held_out_cases


def test_legacy_holdout_fixtures_still_accept_string_ids():
    fixtures = [
        {"id": key, "repo": repo, "split": split,
         "steps": [{"step_name": "s", "log": "failed"}], "evidence": [2]}
        for key, repo, split in [("build-A", "alpha/a", "train"), ("build-B", "beta/b", "test")]
    ]
    assert [row[0] for row in held_out_cases(fixtures)] == ["build-B"]


def test_source_keeps_cleaned_physical_numbers_and_only_exposes_sanitized_logs(tmp_path):
    path = tmp_path / "logs.json"
    path.write_text(json.dumps([{
        "id": 3, "repo": "demo/r", "split": "test",
        "steps": [{"step_name": "build", "log": 'secret={\n"x":"private-value"\n}\n\x1b[31mfailed\x1b[0m'}],
        "evidence": [3, 5], "source_chunk_lines": [2, 4], "why": "label-only",
    }]), encoding="utf-8")
    case, = source_cases(path)
    assert case.case_id == 3 and case.repo == "demo/r"
    assert case.gold == {3, 5}
    assert case.log.splitlines() == ["STEP build", 'secret="***"', "", "", "failed"]
    assert "private-value" not in repr(case) and "label-only" not in repr(case)


@pytest.mark.parametrize("evidence", ([], [True], [1], [3], [4]))
def test_rejects_invalid_original_gold(tmp_path, evidence):
    path = tmp_path / "logs.json"
    path.write_text(json.dumps([{
        "id": 1, "repo": "demo/r", "steps": [{"step_name": "s", "log": "err\n\n"}],
        "evidence": evidence,
    }]), encoding="utf-8")
    with pytest.raises(ValueError, match="Evidence"):
        source_cases(path)


def test_database_reads_only_requested_split_and_joins_external_labels(tmp_path):
    database = tmp_path / "input.sqlite"
    labels = tmp_path / "labels.json"
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("CREATE TABLE cases (id INTEGER, repo TEXT, split TEXT, log TEXT)")
        db.execute("CREATE TABLE labels (id INTEGER, evidence TEXT, why TEXT)")
        db.execute("INSERT INTO labels VALUES (1, '[99]', 'label-only')")
        db.executemany("INSERT INTO cases VALUES (?, ?, ?, ?)", [
            (2, "other/r", "test", "bad"), (1, "demo/r", "train", "token=private-value\nbad")])
    labels.write_text('{"1":{"lines":[2],"why":"answer-only"},"2":{}}', encoding="utf-8")
    case, = database_cases(database, tmp_path, split="train")
    assert case.case_id == 1 and case.gold == {2} and case.log == "token=***\nbad"
    with pytest.raises(ValueError, match="Missing external line evidence"):
        database_cases(database, tmp_path)
    labels.write_text('{"1":{"lines":[2]},"2":{"lines":[1]}}', encoding="utf-8")
    assert [case.case_id for case in database_cases(database, tmp_path)] == [1, 2]
    (tmp_path / "duplicate.json").write_text('{"2":{"lines":[1]}}', encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate external label"):
        database_cases(database, tmp_path)
