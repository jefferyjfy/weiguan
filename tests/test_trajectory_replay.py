"""Unit tests for the real incident dataset and execution trajectory replay pipeline."""
from __future__ import annotations

import json
from pathlib import Path

from evals.trajectory_replay import (
    build_default_incident_dataset,
    evaluate_trajectories,
    main as replay_main,
    render_trajectory_markdown,
)


def test_incident_dataset_and_trajectory_replay_metrics():
    cases = build_default_incident_dataset()
    assert len(cases) >= 16
    categories = {c.category for c in cases}
    assert categories == {"backend_ops", "multilang_ci", "security_hitl", "out_of_scope"}

    report = evaluate_trajectories(cases)
    assert report["case_count"] == len(cases)
    metrics = report["metrics"]

    assert metrics["retrieval_recall"] >= 0.85
    assert metrics["evidence_line_hit_rate"] >= 0.90
    assert metrics["tool_call_accuracy"] == 1.0
    assert metrics["root_cause_accuracy"] >= 0.95
    assert metrics["line_invariance_pass_rate"] == 1.0
    assert metrics["hitl_guardrail_pass_rate"] == 1.0

    md = render_trajectory_markdown(report)
    assert "检索召回率" in md
    assert "工具调用准确率" in md
    assert "排障根因准确率" in md


def test_trajectory_replay_cli_outputs_json_and_markdown(tmp_path: Path):
    out_json = tmp_path / "traj_report.json"
    out_md = tmp_path / "traj_report.md"
    rc = replay_main(["--output-json", str(out_json), "--output-md", str(out_md), "--quiet"])
    assert rc == 0
    assert out_json.is_file()
    assert out_md.is_file()

    saved = json.loads(out_json.read_text(encoding="utf-8"))
    assert saved["case_count"] >= 16
    assert saved["metrics"]["tool_call_accuracy"] == 1.0
