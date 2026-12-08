"""Evaluate shipped CI retrieval offline on labelled test cases, without fitting weights."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
from statistics import mean

from evals.benchmark_inputs import held_out_ids, unique_json_keys
from evals.train_ci import baseline
from guanwei.interfaces.ci_examples import FIXTURES, clean
from guanwei.retrieval.ci_context import prepare_ci_context
from guanwei.retrieval.ci_ranker import ANSI, MODEL, candidates, ranked


def held_out_cases(fixtures):
    """Use the same cleaned line numbers as the service and the label preparation script."""
    held_out = held_out_ids((f["id"], f["repo"], f["split"]) for f in fixtures)
    return [(f["id"], f["repo"], clean(f["steps"])[0], f["evidence"])
            for f in fixtures if f["id"] in held_out]


def database_cases(database, labels_dir):
    """Read test logs from the prepared database and join their external line labels by ID."""
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        held_out = held_out_ids(db.execute("SELECT id, repo, split FROM cases"))
        rows = list(db.execute("SELECT id, repo, log FROM cases WHERE split='test' ORDER BY id"))
    wanted = {str(case_id) for case_id in held_out}
    labels = {}
    for path in sorted(labels_dir.glob("*.json")):
        annotations = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_json_keys)
        for key in wanted.intersection(annotations):
            if key in labels:
                raise ValueError(f"Duplicate test label for case {key} in {path.name}")
            labels[key] = annotations[key]["lines"]
    missing = wanted.difference(labels)
    if missing:
        raise ValueError(f"Missing test labels for cases {', '.join(sorted(missing))}")
    return [(case_id, repo, log, labels[str(case_id)]) for case_id, repo, log in rows]


def ranking_metrics(pairs):
    hits1, hits5, rr, recalls = 0, 0, [], []
    for order, gold in pairs:
        top = order[:5]
        positions = [rank for rank, number in enumerate(top, 1) if number in gold]
        hits1 += bool(positions and positions[0] == 1)
        hits5 += bool(positions)
        rr.append(1 / positions[0] if positions else 0)
        recalls.append(len(gold.intersection(top)) / len(gold))
    return {"hit_at_1": hits1 / len(rr), "hit_at_5": hits5 / len(rr),
            "mrr_at_5": mean(rr), "recall_at_5": mean(recalls)}


def evaluate(cases):
    """Rank anchors for every case. Separately measure what the service actually shows first."""
    model_bytes = MODEL.read_bytes()
    model = json.loads(model_bytes)
    methods = ("tail", "keywords", "specific", "shipped")
    rows = []
    dataset_hash = hashlib.sha256()
    for case_id, repo, log, evidence in sorted(cases, key=lambda row: row[0]):
        lines = [ANSI.sub("", line) for line in log.splitlines()]
        gold = set(evidence)
        if (not gold or not all(type(n) is int for n in evidence)
                or not gold.issubset(n for n, _ in candidates(lines))):
            raise ValueError(f"Invalid labelled evidence for case {case_id}")
        case_data = json.dumps([case_id, repo, log, sorted(gold)], ensure_ascii=False)
        dataset_hash.update((case_data + "\n").encode("utf-8"))
        orders = {method: baseline(lines, method) for method in methods[:-1]}
        orders["shipped"] = [n for _, n in ranked(lines, model)]
        context = prepare_ci_context(log)
        initial = context["ci_evidence"]
        visible = {item["line"] for item in initial}
        complete = {item["line"] for item in initial
                    if ANSI.sub("", item["text"]) == lines[item["line"] - 1]}
        rows.append({"id": case_id, "gold": sorted(gold), "rankings": orders,
                     "route": context["ci_route"], "initial_lines": len(initial),
                     "labelled_lines_selected": len(gold & visible),
                     "labelled_lines_shown_in_full": len(gold & complete)})
    if not rows:
        raise ValueError("No labelled test cases")
    routes = {}
    for route in sorted({row["route"] for row in rows}):
        group = [row for row in rows if row["route"] == route]
        routes[route] = {
            "cases": len(group),
            "cases_with_labelled_line": sum(row["labelled_lines_selected"] > 0 for row in group),
            "mean_labelled_line_recall": mean(row["labelled_lines_selected"] / len(row["gold"])
                                             for row in group),
            "mean_complete_line_recall": mean(row["labelled_lines_shown_in_full"] / len(row["gold"])
                                              for row in group),
        }
    metrics = {m: ranking_metrics((r["rankings"][m], set(r["gold"])) for r in rows) for m in methods}
    return {"test_cases": len(rows), "weights_sha256": hashlib.sha256(model_bytes).hexdigest(),
            "test_cases_sha256": dataset_hash.hexdigest(), "anchor_ranking": metrics,
            "initial_context_by_route": routes, "details": rows}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--source", type=Path, help="JSON in the same format as ci_examples.json")
    source.add_argument("--database", type=Path, help="Existing SQLite database with a cases table")
    parser.add_argument("--labels-dir", type=Path, help="Directory of JSON case ID to {lines: [...]} maps")
    args = parser.parse_args(argv)
    if bool(args.database) != bool(args.labels_dir):
        parser.error("--database and --labels-dir must be used together")
    try:
        if args.database:
            cases = database_cases(args.database, args.labels_dir)
            origin = {"database": str(args.database), "labels_dir": str(args.labels_dir)}
        else:
            path = args.source or FIXTURES
            cases = held_out_cases(json.loads(path.read_text(encoding="utf-8")))
            origin = {"fixtures": str(path)}
        report = evaluate(cases)
    except (ValueError, KeyError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print(json.dumps({"source": origin, **report}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
