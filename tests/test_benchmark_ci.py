"""Owner isolation, case-macro ranking metrics and initial evidence accounting."""
from collections import Counter

import pytest

from evals.benchmark_ci import aggregate, benchmark, context_ratio
from evals.benchmark_inputs import Case, owner_folds, validate_folds


def examples():
    # The same owner appears under different repositories and old split labels.
    repos = ["alpha/a", "alpha/b", "beta/c", "gamma/a", "delta/h", "eta/g", "eta/h"]
    return [Case(i, repo, "train" if i % 2 else "test", "some log", frozenset({1}))
            for i, repo in enumerate(repos)]


def partition(test_groups, count):
    return [(tuple(i for i in range(count) if i not in group), tuple(group))
            for group in test_groups]


def test_validate_owner_isolation_even_when_repositories_differ():
    cases = examples()
    valid = partition([(0, 1), (2,), (3,), (4,), (5, 6)], len(cases))
    assert list(validate_folds(cases, valid)) == valid
    broken = partition([(0,), (1, 2), (3,), (4,), (5, 6)], len(cases))
    with pytest.raises(ValueError):
        validate_folds(cases, broken)


def test_validate_every_case_is_held_out_exactly_once():
    cases = examples()
    # Each fold alone has separate owners, but one owner gets tested twice.
    broken = partition([(0, 1), (2,), (2,), (4,), (5, 6)], len(cases))
    with pytest.raises(ValueError):
        validate_folds(cases, broken)


def test_group_kfold_predicts_every_case_without_fitting_its_vocabulary(monkeypatch):
    pytest.importorskip("sklearn", reason="GroupKFold is an offline training dependency")
    from evals import benchmark_models

    cases = [Case(c.case_id, c.repo, c.split, f"starting build\nuniqueterm{c.case_id} error",
                  frozenset({2})) for c in examples()]
    owner = [case.repo.partition("/")[0] for case in cases]
    test_indices = []
    folds = owner_folds(cases)
    assert len(folds) == 5
    for train, test in folds:
        assert train and test
        assert set(train).isdisjoint(test)
        assert set(train) | set(test) == set(range(len(cases)))
        assert {owner[i] for i in train}.isdisjoint(owner[i] for i in test)
        test_indices.extend(test)
    assert Counter(test_indices) == Counter(range(len(cases)))

    # Exercise the real training and prediction path. A unique token present
    # only in a held-out log must be out of vocabulary for that case's model.
    predicted = []
    predict = benchmark_models.predict_case

    def verify_vocabulary(models, lines, features):
        token = lines[1].split()[0]
        assert token not in models.vectorizer.vocabulary_
        assert "error" in models.vectorizer.vocabulary_
        predicted.append(token)
        return predict(models, lines, features)

    monkeypatch.setattr(benchmark_models, "predict_case", verify_vocabulary)
    benchmark(cases)
    assert Counter(predicted) == Counter(f"uniqueterm{i}" for i in range(len(cases)))


def test_case_macro_metrics_and_median_retained_characters():
    # Multiple relevant lines count towards recall; a relevant line ranked 6th is a miss.
    results = iter([([9, 8, 7, 4], {8, 4, 3}, 0.9),
                    ([21, 22, 23, 24, 25, 26], {26}, 0.01),
                    ([1], {1}, 0.1)])
    metrics = aggregate(results)
    assert metrics["hit_at_1"] == pytest.approx(1 / 3)
    assert metrics["hit_at_5"] == pytest.approx(2 / 3)
    assert metrics["mrr_at_5"] == pytest.approx((1 / 2 + 1) / 3)
    assert metrics["recall_at_5"] == pytest.approx((2 / 3 + 1) / 3)
    assert metrics["precision_at_5"] == pytest.approx((2 + 1) / (5 * 3))
    assert metrics["median_context_ratio"] == pytest.approx(0.1)


def test_context_ratio_counts_headers_and_neighbors_once():
    lines = ["STEP compile", "a", "bad", "nearby", "tail", "z" * 1000]
    # Evidence for anchors 3 and 4 consists of lines 1 to 5.
    assert context_ratio(lines, [3, 4], False) == pytest.approx(
        sum(map(len, lines[:5])) / sum(map(len, lines)))
    assert context_ratio(lines, [3, 4], True) == 1
