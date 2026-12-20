"""Tests for the Three-Layer Agent Accuracy Benchmark and Stage-1/Stage-2 calibrated reranking."""
from __future__ import annotations

from evals.agent_accuracy_benchmark import (
    evaluate_log_dataset,
    evaluate_source_routing,
    evaluate_tool_trajectory_and_repair,
    format_markdown,
    run_three_layer_benchmark,
)
from guanwei.interfaces.ci_examples import FIXTURES
from evals.benchmark_inputs import source_cases
from guanwei.retrieval import hybrid_search


def test_stage1_prior_breaks_cross_encoder_saturation_ties_without_weakening_gate(monkeypatch):
    # Stage-1 RRF places exact lexical match doc "exact_chunk" at rank 0 and adjacent section chunk at rank 4.
    # Cross-Encoder saturates at 0.968 vs 0.985 on both; Stage-1 prior preserves "exact_chunk" at #1
    # while keeping raw Cross-Encoder scores untouched and rejecting <0.5 candidates.
    docs = [
        {"id": "exact_chunk", "text": "exact parameter match"},
        {"id": "low_noise_1", "text": "unrelated 1"},
        {"id": "low_noise_2", "text": "unrelated 2"},
        {"id": "neighbor_chunk", "text": "same chapter intro"},
    ]
    monkeypatch.setattr(hybrid_search, "score", lambda q, texts: [0.968, 0.21, 0.49, 0.985])

    ranked = hybrid_search.rerank_candidates("parameter tuning", docs, 0.5)
    assert [d["id"] for d in ranked] == ["exact_chunk", "neighbor_chunk"]
    assert ranked[0]["score"] == 0.968
    assert ranked[1]["score"] == 0.985


def test_three_layer_accuracy_components_meet_quality_gates():
    jb_cases = source_cases(FIXTURES)
    log_metrics = evaluate_log_dataset([(c.case_id, c.repo, c.log, set(c.gold)) for c in jb_cases])
    assert log_metrics["case_hit_rate"] == 1.0
    assert log_metrics["block_hit_at_1"] == 1.0

    routing = evaluate_source_routing()
    assert routing["routing_accuracy"] >= 0.95
    assert routing["code_pollution_block_rate"] == 1.0

    repair = evaluate_tool_trajectory_and_repair()
    assert repair["schema_error_interception_rate"] == 1.0
    assert repair["single_turn_self_repair_rate"] == 1.0
    assert repair["persistent_error_fuse_rate"] == 1.0

    full = run_three_layer_benchmark(logchunks_stride=0, run_live_rag=False)
    md = format_markdown(full)
    assert "三层质量门" in md
    assert full["layer3_outcome_and_groundedness"]["sse_invalid_citation_block_rate"] == 1.0
