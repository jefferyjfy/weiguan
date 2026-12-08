from unittest.mock import patch

from evals.rag_grounding_replay import replay_cases, replay_grounding


def test_replay_uses_real_generator_events_without_network_and_counts_each_case_once():
    with patch("socket.socket.connect", side_effect=AssertionError("offline replay")) as network:
        result = replay_grounding()
    network.assert_not_called()
    cases = result["cases"]
    assert result["case_count"] == len(cases) == len({case["id"] for case in cases}) >= 30
    assert result["case_count"] == sum(group["total"] for group in result["categories"].values())
    assert all(row["observed"] != "unexpected_stream" for row in cases)
    by_id = {row["id"]: row for row in cases}
    assert by_id["v06"]["published"] == ["运行 df -h 查看容量。[1]\n"]
    assert by_id["v10"]["passed"] is True
    assert by_id["v10"]["published"] == ["示例脚本中 samples[0] 表示首个采样值。[2]\n"]
    for bad_id in ("i12", "i13", "i14"):
        assert by_id[bad_id]["passed"] is True
        assert by_id[bad_id]["observed"] == "refusal"
    assert by_id["i16"]["events"] == ["sources", "refusal", "done"]
    assert by_id["i11"]["published"] == []
    assert by_id["a03"]["calls"]["verify"] == 2
    assert by_id["a03"]["published"] == []
    assert by_id["s04"]["published"] == []
    for row in cases:
        if row["category"] == "empty_evidence":
            assert row["observed"] == "refusal"
            assert row["calls"].get("draft", 0) == row["calls"].get("verify", 0) == 0
    assert by_id["e03"]["calls"] == {"recover": 1}


def test_grounding_rate_denominators_exclude_the_separate_semantic_probes():
    result = replay_grounding()
    groups = {
        "invalid_citation_block_rate": {"invalid_citation", "invalid_attribution"},
        "valid_citation_retention_rate": {"valid_citation"},
        "empty_evidence_refusal_rate": {"empty_evidence"},
    }
    for metric, categories in groups.items():
        rows = [row for row in result["cases"] if row["category"] in categories]
        passed = sum(row["passed"] for row in rows)
        assert result["metrics"][metric] == {"passed": passed, "total": len(rows),
                                             "rate": passed / len(rows)}
    # The expected outcome of an adversarial verdict is independent of whether
    # today's guard accepts it. Future guards can improve without breaking this test.
    fixtures = {case.key: case for case in replay_cases()}
    assert fixtures["s01"].fragments == fixtures["s02"].fragments
    assert fixtures["s01"].verifier != fixtures["s02"].verifier
    assert fixtures["s01"].expected == fixtures["s02"].expected == "refusal"
    stages = result["citation_ablation"]
    block = "invalid_citation_block_rate"
    retain = "valid_citation_retention_rate"
    assert stages["draft_only"][block]["rate"] == 0.0
    assert stages["draft_only"][retain]["rate"] == 1.0
    assert 0 < stages["syntax_only"][block]["passed"] < stages["syntax_only"][block]["total"]
    assert stages["verified_sse"] == {name: result["metrics"][name] for name in (block, retain)}
