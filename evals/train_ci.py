"""Train the line ranker, persist portable weights, score unseen repositories."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import random
import re
import sqlite3
from statistics import mean
from tempfile import NamedTemporaryFile

from evals.prepare_ci import ROOT, prepare
from guanwei.retrieval.ci_ranker import (
    ANSI, CONTEXT_FEATURES, NAMES, PATTERNS, candidates, feature_rows, ranked,
)

KEYWORD = re.compile(r"error|fail|exception|assert", re.I)
SPECIFIC = re.compile(r"\.py:\d+|\w+(?:Error|Exception)\b|\b[A-Z]{1,4}\d{3,4}\b|would reformat")


def training_numbers(lines, positives, rng):
    """Sample case-balanced labels; identical copies of a positive are never negatives."""
    texts = {lines[n-1].strip() for n in positives}
    pool = [n for n, text in candidates(lines) if text.strip() not in texts]
    return [(1, sorted(positives)), (0, rng.sample(pool, min(len(pool), 200)))]


def training_data(rows, labels, *, include_owners=False):
    rng = random.Random(42)
    X, y, mass, owners = [], [], [], []
    for cid, repo, split, log in rows:
        if split != "train":
            continue
        lines = [ANSI.sub("", line) for line in log.splitlines()]
        gold = set(labels[cid]["lines"])
        if not gold or any(type(n) is not int or not 1 <= n <= len(lines) for n in gold):
            raise ValueError("Invalid training evidence")
        # Redaction can remove the text of some labelled lines while preserving line numbers.
        positives = gold.intersection(n for n, _ in candidates(lines))
        if not positives:
            continue
        classes = training_numbers(lines, positives, rng)
        wanted = {n for _, numbers in classes for n in numbers}
        vectors = {n: vector for n, _, vector in feature_rows(lines) if n in wanted}
        for cls, numbers in classes:
            for n in numbers:
                X.append(vectors[n])
                y.append(cls)
                mass.append(1 / len(numbers))
                owners.append(repo.partition("/")[0])
    return (X, y, mass, owners) if include_owners else (X, y, mass)


def fit_v2_lr(X, y, mass, groups):
    """Choose context shrinkage only on the current training owners, then export raw coordinates."""
    import numpy as np
    from sklearn.linear_model import LogisticRegression
    from sklearn.model_selection import GroupKFold
    from threadpoolctl import threadpool_limits

    matrix = np.asarray(X, dtype=np.float64)
    labels, weights, owners = np.asarray(y), np.asarray(mass), np.asarray(groups)
    owner_count = len(set(owners))
    if matrix.shape != (len(labels), len(NAMES)) or len(weights) != len(labels) or len(owners) != len(labels):
        raise ValueError("Inconsistent CI training dimensions")
    if len(np.unique(labels)) != 2:
        raise ValueError("CI training requires both label classes")
    scales = [0.25, 0.5, 1.0]
    columns = [NAMES.index(name) for name in CONTEXT_FEATURES]
    losses = []
    n_splits = min(3, owner_count) if owner_count >= 2 else 0
    folds = list(GroupKFold(n_splits).split(matrix, groups=owners)) if n_splits else []
    for train, validation in folds:
        if set(owners[train]).intersection(owners[validation]):
            raise ValueError("Inner training and validation owners overlap")
    settings = dict(C=1, solver="lbfgs", max_iter=500, tol=1e-8)
    with threadpool_limits(limits=2):
        for scale in scales if folds else ():
            scaled = matrix.copy()
            scaled[:, columns] *= scale
            total_loss = 0.0
            for train, validation in folds:
                clf = LogisticRegression(**settings).fit(scaled[train], labels[train], sample_weight=weights[train])
                scores = clf.decision_function(scaled[validation])
                # Stable binary cross entropy for raw logits, weighted by training case and class.
                loss = np.logaddexp(0, (1 - 2 * labels[validation]) * scores)
                total_loss += float(np.dot(weights[validation], loss))
            losses.append(total_loss / float(weights.sum()))
        best = scales[losses.index(min(losses))] if losses else 1.0
        scaled = matrix.copy()
        scaled[:, columns] *= best
        clf = LogisticRegression(**settings).fit(scaled, labels, sample_weight=weights)
        clf.coef_[:, columns] *= best

    return clf, dict(criterion="weighted_log_loss", owner_count=owner_count,
                     inner_folds=n_splits, scales=scales, selected_scale=best, validation_loss=losses)


def baseline(lines, mode):
    """All arms return five distinct non-empty lines, latest first for ties."""
    best = {}
    for n, text in candidates(lines):
        key = text.strip()
        points = int(mode != "tail" and bool(KEYWORD.search(key[:500])))
        if mode == "specific" and SPECIFIC.search(key[:500]):
            points = 2
        best[key] = (points, n)
    return [n for _, n in sorted(best.values(), reverse=True)[:5]]


def evaluate(rows, labels, model):
    results = []
    for cid, repo, split, log in rows:
        if split != "test":
            continue
        lines = log.splitlines()
        gold = set(labels[cid]["lines"])
        orders = {m: baseline(lines, m) for m in ("tail", "keywords", "specific")}
        orders["trained"] = [n for _, n in ranked(lines, model)]
        results.append(dict(
            id=cid, repo=repo, num_lines=len(lines), reference=sorted(gold),
            rankings=orders,
        ))
    metrics = {}
    for method in results[0]["rankings"]:
        pairs = [(r["rankings"][method], set(r["reference"])) for r in results]
        metrics[method] = dict(
            hit1=sum(q[0] in g for q, g in pairs),
            hit5=sum(bool(set(q) & g) for q, g in pairs),
            precision5=round(mean(len(set(q) & g) / len(q) for q, g in pairs), 4),
        )
    return dict(cases=len(results), metrics=metrics, details=results)


def _read_split(database, labels_dir, split):
    if labels_dir is not None:
        from evals.benchmark_inputs import database_cases
        cases = database_cases(database, labels_dir, split=split)
        return ([(c.case_id, c.repo, c.split, c.log) for c in cases],
                {c.case_id: {"lines": c.gold} for c in cases})

    # The demo DB stores annotations in a separate table in the same file.
    from evals.evaluate_ci import held_out_ids
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        held_out_ids(db.execute("SELECT id, repo, split FROM cases"))
        rows = list(db.execute("SELECT id,repo,split,log FROM cases WHERE split=? ORDER BY id", (split,)))
        records = db.execute("SELECT id,evidence FROM labels JOIN cases USING (id) WHERE split=?", (split,))
        labels = {cid: {"lines": json.loads(evidence)} for cid, evidence in records}
    if not rows or set(labels) != {r[0] for r in rows}:
        raise ValueError("Incomplete labelled split")
    return rows, labels


def compare_holdout(test_rows, labels, model, reference_path, training_cases):
    """Audit the original shipped v1 model and current fit on the fixed, untouched test owners."""
    from evals.benchmark_ci import aggregate, context_ratio
    from evals.benchmark_models import V1_PATTERNS, _top_five, prepare_case
    from guanwei.retrieval.ci_context import uses_full_ci_context
    import numpy as np

    original_bytes = reference_path.read_bytes()
    original = json.loads(original_bytes)
    fields = original["features"]
    patterns = [original["patterns"][name].replace(r'\"', '"') for name in fields[:-1]]
    if (fields[-1] != "position" or tuple(patterns) != V1_PATTERNS
            or len(fields) != len(original["weights"])):
        raise ValueError("Reference model must use the historical CI feature definitions")
    results = {"v1_lr": [], "v2_lr": []}
    for cid, _, split, log in test_rows:
        if split != "test":
            raise ValueError("Fixed holdout comparison accepts test rows only")
        lines = log.splitlines()
        gold = set(labels[cid]["lines"])
        full = uses_full_ci_context(log)
        # The historical arm uses its full-line feature definitions and supplied weights.
        batch = prepare_case(lines)
        old_scores = batch.v1 @ np.asarray(original["weights"]) + original["bias"]
        keys = [lines[n-1].strip() for n in batch.numbers]
        orders = {"v1_lr": _top_five(batch.numbers, keys, old_scores),
                  "v2_lr": [n for _, n in ranked(lines, model)]}
        for name, order in orders.items():
            results[name].append((order, gold, context_ratio(lines, order, full)))
    return {"train_cases": training_cases, "test_cases": len(test_rows),
            "v1_weights_sha256": hashlib.sha256(original_bytes).hexdigest(),
            "protocol": "Original owner-disjoint split. Each model ranks the same redacted logs. "
                        "First-batch character fraction follows the runtime full/ranked routes.",
            "metrics": {name: aggregate(records) for name, records in results.items()}}


def train(database=None, labels_dir=None, output=None, v1_weights=None):
    import sklearn
    if database is None:
        database = ROOT / "inputs.sqlite"
        if not database.is_file():
            prepare()
    rows, labels = _read_split(database, labels_dir, "train")
    X, y, mass, owners = training_data(rows, labels, include_owners=True)
    clf, selection = fit_v2_lr(X, y, mass, owners)
    model = dict(features=NAMES, patterns=PATTERNS, weights=clf.coef_[0].tolist(),
                 bias=float(clf.intercept_[0]))
    test_rows, test_labels = _read_split(database, labels_dir, "test")
    reports = {
        "candidate_weights.json": model,
        "evaluation.json": dict(training=dict(cases=sum(r[2] == "train" for r in rows),
                                              positive=sum(y), negative=len(y)-sum(y),
                                              sklearn=sklearn.__version__, selection=selection),
                                test=evaluate(test_rows, test_labels, model)),
    }
    if v1_weights is not None:
        reports["holdout_v1_v2.json"] = compare_holdout(test_rows, test_labels, model, v1_weights, len(rows))
    ROOT.mkdir(parents=True, exist_ok=True)
    for filename, report in reports.items():
        path = ROOT / filename
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if output is not None:
        # A running service can load weights while an offline fit replaces them.
        with NamedTemporaryFile("w", dir=output.parent, encoding="utf-8", delete=False) as tmp:
            temp_path = Path(tmp.name)
            json.dump(model, tmp, indent=2)
            tmp.write("\n")
        try:
            temp_path.replace(output)
        finally:
            temp_path.unlink(missing_ok=True)
    print(json.dumps(reports["evaluation.json"]["test"]["metrics"], ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path)
    parser.add_argument("--labels-dir", type=Path)
    parser.add_argument("--v1-weights", type=Path, help="Compare the original portable weights on the fixed test split")
    parser.add_argument("--output", type=Path, help="Write the portable model to this additional path")
    args = parser.parse_args()
    if args.labels_dir and not args.database:
        parser.error("--labels-dir requires --database")
    train(args.database, args.labels_dir, args.output, args.v1_weights)
