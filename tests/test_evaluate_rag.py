"""Chunk-level ranking metrics and evidence/no-evidence decision semantics."""
import math

import pytest

from evals import evaluate_rag as evaluation
from guanwei.retrieval import hybrid_search


def test_binary_ranking_counts_distinct_labels_at_the_first_five_positions():
    scores = evaluation.ranking_metrics(["wrong", "a", "a", "b", "other", "c"], {"a", "b", "c"})
    assert scores["hit_at_1"] == 0 and scores["hit_at_5"] == 1
    assert scores["mrr_at_5"] == pytest.approx(0.5)
    assert scores["recall_at_5"] == pytest.approx(2 / 3)
    actual = 1 / math.log2(3) + 1 / math.log2(5)
    ideal = 1 + 1 / math.log2(3) + 1 / math.log2(4)
    assert scores["ndcg_at_5"] == pytest.approx(actual / ideal)
    assert all(v == 0 for v in evaluation.ranking_metrics([], {"a"}).values())
    assert all(v == 0 for v in evaluation.ranking_metrics(["0"] * 5 + ["a"], {"a"}).values())
    assert all(v == 1 for v in evaluation.ranking_metrics(["a", "b"], {"a", "b"}).values())
    with pytest.raises(ValueError, match="gold"):
        evaluation.ranking_metrics(["a"], set())


def test_more_than_five_gold_chunks_limits_ideal_dcg_but_not_recall_denominator():
    scores = evaluation.ranking_metrics(list("abcdef"), set("abcdef"))
    assert scores["ndcg_at_5"] == 1
    assert scores["recall_at_5"] == pytest.approx(5 / 6)


def test_gate_threshold_is_inclusive_and_f1_positive_class_is_rejection():
    rows = [{"answerable": flag, "max_score": score} for flag, score in [
        (True, 0.5), (True, 0.9), (True, 0.1),
        (False, None), (False, 0.25), (False, 0.4), (False, 0.5),
    ]]
    metrics = evaluation.gate_metrics(rows, 0.5)
    assert (metrics["correct_rejects"], metrics["true_accepts"]) == (3, 2)
    assert (metrics["false_accepts"], metrics["false_refusals"]) == (1, 1)
    assert metrics["rejection_recall"] == 3 / 4
    assert metrics["false_refusal_rate"] == 1 / 3
    assert metrics["accuracy"] == 5 / 7
    assert metrics["f1_rejection"] == 6 / 8
    assert evaluation.gate_metrics(rows, 0)["correct_rejects"] == 1
    with pytest.raises(ValueError, match="threshold"):
        evaluation.gate_metrics(rows, float("nan"))
    with pytest.raises(ValueError, match="needs"):
        evaluation.gate_metrics(rows[:2], 0.1)
    with pytest.raises(ValueError, match="score"):
        evaluation.gate_metrics([{"answerable": True, "max_score": float("nan")}], 0.5)


def test_ranked_and_gated_evaluations_use_exact_production_order(monkeypatch):
    docs = [{"id": str(i), "text": "text" + str(i)} for i in range(7)]
    meta = {"query": "q", "generation": "gen", "dense": ["2", "1"], "sparse": ["3"], "fused": ["0", "1"]}
    monkeypatch.setattr(hybrid_search, "retrieve_candidates", lambda q, root: (dict(meta), docs))
    monkeypatch.setattr(hybrid_search, "score", lambda q, texts: [0.5, 0.3, 0.5, 0.7, 0.1, 0.0, 0.2])
    monkeypatch.setenv("GUANWEI_RAG_THRESHOLD", "0.5")
    question = dict(id="q1", category="exact", query="q", answerable=True, gold_ids={"2"})
    result, = evaluation.retrieve([question], None, workers=1)
    row = evaluation.result_row(question, result)
    actual = hybrid_search.search("q")["sources"]
    assert row["top5"]["reranked"] == ["3", "0", "2", "1", "6"]
    assert row["top5"]["gated"] == [r["id"] for r in actual] == ["3", "0", "2"]
    assert row["max_score"] == 0.7


def test_summary_excludes_outside_from_retrieval_denominators_and_uses_case_macro():
    def example(category, answerable, gold, ranking, score):
        return dict(category=category, answerable=answerable, gold_ids=gold,
                    top5=dict.fromkeys(evaluation.METHODS, ranking), max_score=score)
    rows = [example("exact", True, ["a"], ["a"], 0.5),
            example("exact", True, ["b"], ["b"], 0.5),
            example("semantic", True, ["c"], [], None),
            example("out_of_scope", False, [], ["a"], 0.1)]
    metrics, scan, optimum = evaluation.summarize(rows)
    assert metrics["all"]["fused"]["hit_at_5"] == pytest.approx(2 / 3)
    assert metrics["exact"]["fused"]["hit_at_5"] == 1
    assert metrics["semantic"]["fused"]["hit_at_5"] == 0
    assert [row["threshold"] for row in scan] == [i / 10 for i in range(1, 9)]
    assert optimum == 0.2


def test_benchmark_cannot_use_the_default_index(tmp_path, monkeypatch):
    monkeypatch.setattr(evaluation, "DEFAULT_INDEX", tmp_path)
    with pytest.raises(ValueError, match="separate"):
        evaluation._generation(tmp_path)
    with pytest.raises(ValueError, match="separate"):
        evaluation._generation(tmp_path / "generation")
