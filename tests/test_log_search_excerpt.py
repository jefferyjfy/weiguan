import pytest

from guanwei.retrieval.ci_context import prepare_ci_context
from guanwei.tools.log_search import search_logs


def test_late_match_includes_the_original_error_and_its_context():
    diagnostic = "ModuleNotFoundError: No module named 'datapipe'"
    log = "STEP tests\n" + "x" * 6500 + diagnostic
    result = search_logs(log, "modulenotfounderror")
    assert result == {"hits": [{"line": 2, "text": log.splitlines()[1][-500:],
                                "truncated": True}], "more": False}
    assert diagnostic in result["hits"][0]["text"]


def test_casefold_expansion_maps_first_match_back_to_original_characters():
    line = "ß" * 700 + "first Straße!" + "a" * 700 + "second STRASSE!"
    hit, = search_logs(line, "STRASSE")["hits"]
    assert len(hit["text"]) == 500
    assert "first Straße!" in hit["text"]
    assert "second" not in hit["text"]
    assert hit["text"] in line


def test_query_longer_than_budget_returns_first_500_matching_characters():
    query = "H" + "x" * 600
    line = "prefix " * 150 + query + " tail"
    hit, = search_logs(line, query)["hits"]
    assert hit == {"line": 1, "text": query[:500], "truncated": True}


def test_empty_query_preserves_prefix_and_eight_line_limit():
    line = "A" * 500 + "end"
    result = search_logs("\n".join([line] * 9), "")
    assert result == {"hits": [{"line": n, "text": line[:500], "truncated": True}
                               for n in range(1, 9)], "more": True}


@pytest.mark.parametrize("diagnostic", [
    "ModuleNotFoundError: No module named 'datapipe'",
    " F401 'datetime' imported but unused",
    " src/worker.py:98: unexpected indentation",
])
def test_ranked_preview_includes_the_late_diagnostic_in_its_first_context(diagnostic):
    log = "STEP tests\n" + "x" * 6500 + diagnostic
    result = prepare_ci_context(log)
    assert result["ci_route"] == "ranked"
    last = result["ci_evidence"][-1]
    assert last["line"] == 2 and last["score"] is not None
    assert last["text"] == log.splitlines()[1][-500:] + " …[截断]"
    assert diagnostic in last["text"]


def test_ranked_preview_preserves_context_lines_and_existing_diagnostic_prefix():
    header = "STEP " + "x" * 700 + " ValueError"
    anchor = "ERROR: unable to read input " + "x" * 6500 + " RuntimeError"
    result = prepare_ci_context(header + "\n" + anchor)
    context, hit = result["ci_evidence"]
    assert context == {"line": 1, "score": None, "text": header[:500] + " …[截断]"}
    assert hit["score"] is not None
    assert hit["text"] == anchor[:500] + " …[截断]"
