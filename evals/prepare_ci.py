"""Prepare a local evaluation database from labelled CI examples."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3

from guanwei.config import PROJECT_ROOT
from guanwei.interfaces.ci_examples import FIXTURES, clean

ROOT = PROJECT_ROOT / ".cache" / "ci"


def prepare(source=FIXTURES, output=None):
    destination = Path(output) if output else ROOT / "inputs.sqlite"
    cases = json.loads(Path(source).read_text(encoding="utf-8"))
    destination.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(destination)) as db, db:
        db.execute("BEGIN")
        db.execute("CREATE TABLE IF NOT EXISTS cases("
                   "id INTEGER PRIMARY KEY, repo TEXT, split TEXT, log TEXT, headers TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS labels(id INTEGER PRIMARY KEY, evidence TEXT, why TEXT)")
        db.execute("DELETE FROM cases")
        db.execute("DELETE FROM labels")
        for case in cases:
            log, headers = clean(case["steps"])
            lines = log.splitlines()
            evidence = case["evidence"]
            if case["split"] not in {"train", "test"} or not evidence or not all(
                type(n) is int and 1 <= n <= len(lines) and n not in headers for n in evidence
            ):
                raise ValueError(f"Invalid split or evidence for case {case['id']}")
            db.execute("INSERT INTO cases VALUES (?, ?, ?, ?, ?)",
                       (case["id"], case["repo"], case["split"], log, json.dumps(headers)))
            db.execute("INSERT INTO labels VALUES (?, ?, ?)", (case["id"], json.dumps(evidence), case["why"]))
    return destination


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, nargs="?", default=FIXTURES)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    print(prepare(args.source, args.output))
