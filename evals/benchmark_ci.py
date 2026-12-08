"""Compare line retrieval methods on out-of-fold predictions from unseen CI owners."""
import argparse
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import random
import sqlite3
from statistics import mean, median
import sys
from tempfile import NamedTemporaryFile

from evals.benchmark_inputs import database_cases, owner_folds, source_cases
from evals.evaluate_ci import ranking_metrics
from evals.prepare_ci import ROOT
from evals.train_ci import baseline
from guanwei.retrieval.ci_context import uses_full_ci_context
from guanwei.retrieval.ci_ranker import NAMES, PATTERNS, evidence_for_anchors


RULES = ("tail", "keywords", "specific")
METHODS = (*RULES, "bm25", "tfidf_lr", "v1_lr", "v2_gbdt", "v2_lr")
SOURCES = ("jetbrains", "logchunks")
METRICS = ("hit_at_1", "hit_at_5", "mrr_at_5", "recall_at_5", "precision_at_5",
           "median_context_ratio")
PROTOCOL = (
    "Five-fold GroupKFold groups by the part of repo before the first slash. "
    "Each case is tested once. The original train/test flag is ignored for CV. "
    "Training labels and fitted vocabularies/weights are restricted to training owners. "
    "Ranking metrics are case-macro averages on distinct anchors, Precision@5 divides by five. "
    "Context is the per-case fraction of cleaned log text characters in the first batch, "
    "reported both across all cases and among ranked routes. Full-text routes retain 100%; ranked routes use the runtime "
    "anchor excerpts, neighboring lines and step headers. Text includes truncation markers "
    "and excludes line separators, line-number labels and JSON framing."
)


def aggregate(results):
    """Pool the out-of-fold predictions by case, independently of the fold sizes."""
    rows = list(results)
    if not rows:
        raise ValueError("No held-out predictions")
    metrics = ranking_metrics((order, gold) for order, gold, _ in rows)
    metrics["precision_at_5"] = mean(len(gold.intersection(order[:5])) / 5
                                      for order, gold, _ in rows)
    metrics["median_context_ratio"] = median(ratio for _, _, ratio in rows)
    return metrics


def _summarize(rows):
    metrics = aggregate((order, gold, ratio) for order, gold, ratio, _ in rows)
    ranked = [ratio for _, _, ratio, full in rows if not full]
    metrics["median_ranked_context_ratio"] = median(ranked) if ranked else None
    return metrics


def context_ratio(lines, anchors, full, *, text_chars=None):
    if full:
        return 1.0
    if text_chars is None:
        text_chars = sum(map(len, lines))
    evidence = evidence_for_anchors(lines, dict.fromkeys(anchors))
    return sum(len(row["text"]) for row in evidence) / text_chars


def _prepare_log(log):
    from evals.benchmark_models import prepare_case
    return prepare_case(log.splitlines())


def _log(message):
    print(message, file=sys.stderr, flush=True)


def _prepare_features(cases, workers):
    # Each worker extracts features from one unlabelled log. No vocabulary, fitted
    # statistic, reference lines or other cases enter this operation.
    def collect(iterator):
        cache = []
        for i, features in enumerate(iterator, 1):
            cache.append(features)
            if i % 50 == 0 or i == len(cases):
                _log(f"Prepared {i}/{len(cases)} logs")
        return cache

    logs = (case.log for case in cases)
    if workers == 1:
        return collect(map(_prepare_log, logs))
    with ProcessPoolExecutor(max_workers=workers) as pool:
        return collect(pool.map(_prepare_log, logs))


def _digest(cases):
    digest = hashlib.sha256()
    for case in cases:
        meta = json.dumps([case.case_id, case.repo, sorted(case.gold)]).encode("utf-8")
        digest.update(meta + b"\n")
        digest.update(hashlib.sha256(case.log.encode("utf-8")).digest())
    return digest.hexdigest()


def benchmark(cases, *, workers=1):
    import sklearn
    from threadpoolctl import threadpool_limits
    from evals.benchmark_models import MODEL_SETTINGS, fit_fold, predict_case, sample_case

    folds = owner_folds(cases)
    cached = _prepare_features(cases, workers)
    results = defaultdict(list)
    fold_reports = []
    full_cases = 0
    gold_lines = hidden_lines = affected_cases = fully_hidden_cases = 0
    with threadpool_limits(limits=2):
        for fold, (train, test) in enumerate(folds, 1):
            _log(f"Fold {fold}/{len(folds)}: {len(train)} train, {len(test)} test")
            rng = random.Random(42)
            samples = [sample_case(cases[i].log.splitlines(), cached[i], cases[i].gold, rng)
                       for i in train]
            train_owners = [cases[i].repo.partition("/")[0] for i in train]
            models = fit_fold(samples, train_owners)
            del samples
            fold_results = defaultdict(list)
            for i in test:
                case = cases[i]
                lines = case.log.splitlines()
                predictions = predict_case(models, lines, cached[i])
                predictions.update({rule: baseline(lines, rule) for rule in RULES})
                hidden = sum(not lines[n - 1].strip() or lines[n - 1].startswith("STEP ")
                             for n in case.gold)
                gold_lines += len(case.gold)
                hidden_lines += hidden
                affected_cases += int(hidden > 0)
                fully_hidden_cases += int(hidden == len(case.gold))
                full = uses_full_ci_context(case.log)
                full_cases += int(full)
                text_chars = sum(map(len, lines))
                for method in METHODS:
                    order = predictions[method]
                    ratio = context_ratio(lines, order, full, text_chars=text_chars)
                    fold_results[method].append((order, case.gold, ratio, full))
            for method in METHODS:
                results[method].extend(fold_results[method])
            fold_reports.append({
                "fold": fold, "train_cases": len(train), "test_cases": len(test),
                "train_owners": sorted(set(train_owners)),
                "test_owners": sorted({cases[i].repo.partition("/")[0] for i in test}),
                "test_ids": [cases[i].case_id for i in test],
                "v2_training_selection": models.v2_selection,
                "metrics": {method: _summarize(fold_results[method]) for method in METHODS},
            })
    return {
        "cases": len(cases), "owners": len({case.repo.partition("/")[0] for case in cases}),
        "cleaned_cases_sha256": _digest(cases), "sklearn_version": sklearn.__version__,
        "v2_features": NAMES, "v2_patterns_sha256": hashlib.sha256(
            json.dumps(PATTERNS, sort_keys=True).encode("utf-8")
        ).hexdigest(),
        "routes": {"full": full_cases, "ranked": len(cases) - full_cases},
        "labels": {"gold_lines": gold_lines, "unrankable_after_redaction": hidden_lines,
                   "affected_cases": affected_cases, "fully_hidden_cases": fully_hidden_cases},
        "settings": MODEL_SETTINGS, "protocol": PROTOCOL, "folds": fold_reports,
        "metrics": {method: _summarize(results[method]) for method in METHODS},
    }


def _markdown(reports):
    parts = ["# CI anchor ranking by held-out owner", "", PROTOCOL, ""]
    for name, report in reports.items():
        parts.extend([f"## {name} ({report['cases']} cases, {report['owners']} owners)",
                      "", "| Method | Hit@1 | Hit@5 | MRR@5 | Recall@5 | Precision@5 | Median context retained (all) | Median context retained (ranked) |",
                      "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"])
        for method in METHODS:
            metrics = report["metrics"][method]
            ranked = metrics.get("median_ranked_context_ratio")
            parts.append("| " + " | ".join([method, *[f"{metrics[k]:.4f}" for k in METRICS[:-1]],
                                           f"{metrics['median_context_ratio']:.2%}",
                                           f"{ranked:.2%}" if ranked is not None else "—"]) + " |")
        parts.extend(["", f"Full-text routes: {report['routes']['full']}. "
                      f"Ranked routes: {report['routes']['ranked']}.", ""])
    return "\n".join(parts)


def _replace(path, content):
    # Readers should never see a partial report (including after a failed rerun).
    with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
        tmp.write(content)
    Path(tmp.name).replace(path)


@contextmanager
def _report_lock(root):
    # The two CLI runs may finish together. Protect the shared read/merge/write
    # across processes; the OS releases this advisory lock if a writer exits.
    with (root / ".benchmark-report.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)


def write_reports(root, name, report):
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    with _report_lock(root):
        _replace(folder / "benchmark_report.json", json.dumps(report, ensure_ascii=False, indent=2))
        _replace(folder / "benchmark_report.md", _markdown({name: report}))
        reports = {}
        for source_name in SOURCES:
            path = root / source_name / "benchmark_report.json"
            if path.is_file():
                reports[source_name] = json.loads(path.read_text(encoding="utf-8"))
        _replace(root / "benchmark_report.json", json.dumps(reports, ensure_ascii=False, indent=2))
        _replace(root / "benchmark_report.md", _markdown(reports))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--database", type=Path, help="Prepared JetBrains cases SQLite")
    source.add_argument("--source", type=Path, help="Converted LogChunks JSON fixtures")
    parser.add_argument("--labels-dir", type=Path, help="External JetBrains label maps")
    parser.add_argument("--output-dir", type=Path, default=ROOT)
    parser.add_argument("--workers", type=int, choices=range(1, 9), default=3,
                        help="Processes for per-log feature extraction (default 3)")
    args = parser.parse_args(argv)
    if bool(args.database) != bool(args.labels_dir):
        parser.error("--database and --labels-dir must be used together")
    try:
        if args.database:
            name = "jetbrains"
            cases = database_cases(args.database, args.labels_dir)
        else:
            name = "logchunks"
            cases = source_cases(args.source)
        _log(f"Loaded {len(cases)} {name} cases")
        report = benchmark(cases, workers=args.workers)
        report["source"] = (args.database or args.source).name
        write_reports(args.output_dir, name, report)
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.error(str(exc))
    print(_markdown({name: report}))


if __name__ == "__main__":
    main()
