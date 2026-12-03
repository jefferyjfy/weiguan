"""Train the line ranker, persist portable weights, score unseen repositories."""
from contextlib import closing
import json
import random
import re
import sqlite3
from statistics import mean

from evals.prepare_ci import ROOT, prepare
from guanwei.retrieval.ci_ranker import (
    NAMES, PATTERNS, candidates, features, ranked,
)

KEYWORD = re.compile(r"error|fail|exception|assert", re.I)
SPECIFIC = re.compile(r"\.py:\d+|\w+(?:Error|Exception)\b|\b[A-Z]{1,4}\d{3,4}\b|would reformat")


def training_data(rows, labels):
    rng = random.Random(42)
    X, y, mass = [], [], []
    for cid, repo, split, log in rows:
        if split != "train":
            continue
        lines = log.splitlines()
        positives = set(labels[cid]["lines"])
        # Do not treat identical unlabelled repetitions as spurious negatives.
        texts = {lines[n-1].strip() for n in positives}
        pool = [n for n, s in candidates(lines) if s.strip() not in texts]
        negatives = rng.sample(pool, min(len(pool), 200))
        for cls, numbers in [(1, sorted(positives)), (0, negatives)]:
            if not numbers:
                raise ValueError(f"Case {cid} is missing class {cls}")
            for n in numbers:
                X.append(features(lines[n-1], n, len(lines)))
                y.append(cls)
                mass.append(1 / len(numbers))
    return X, y, mass


def baseline(lines, mode):
    """All arms return five distinct non-empty lines, latest first for ties."""
    best = {}
    for n, text in candidates(lines):
        key = text.strip()
        points = int(mode != "tail" and bool(KEYWORD.search(key)))
        if mode == "specific" and SPECIFIC.search(key):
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
            why=labels[cid]["why"], rankings=orders,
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


def train():
    import sklearn
    from sklearn.linear_model import LogisticRegression
    data = ROOT / "inputs.sqlite"
    if not data.is_file():
        prepare()
    with closing(sqlite3.connect(data.as_uri() + "?mode=ro", uri=True)) as db:
        rows = list(db.execute("SELECT id,repo,split,log FROM cases ORDER BY id"))
        labels = {cid: {"lines": json.loads(evidence), "why": why}
                  for cid, evidence, why in db.execute("SELECT id,evidence,why FROM labels")}
    if set(labels) != {row[0] for row in rows}:
        raise ValueError("Label IDs do not match the input")
    groups = [{r[1].split("/")[0] for r in rows if r[2] == split} for split in ("train", "test")]
    if not all(groups) or groups[0] & groups[1]:
        raise ValueError("Training and test cases must come from separate nonempty groups")
    X, y, mass = training_data(rows, labels)
    clf = LogisticRegression(C=1, solver="lbfgs", max_iter=500, tol=1e-8)
    clf.fit(X, y, sample_weight=mass)
    model = dict(features=NAMES, patterns=PATTERNS, weights=clf.coef_[0].tolist(),
                 bias=float(clf.intercept_[0]))
    reports = {
        "candidate_weights.json": model,
        "evaluation.json": dict(training=dict(cases=sum(r[2] == "train" for r in rows),
                                              positive=sum(y), negative=len(y)-sum(y),
                                              sklearn=sklearn.__version__),
                                test=evaluate(rows, labels, model)),
    }
    for filename, report in reports.items():
        path = ROOT / filename
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(reports["evaluation.json"]["test"]["metrics"], ensure_ascii=False))


if __name__ == "__main__":
    train()
