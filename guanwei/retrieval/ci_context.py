"""Choose the same initial CI evidence for preview and formal diagnosis."""
from guanwei.config import CI_FULL_TEXT_CHARS


def number_lines(log):
    return "\n".join(f"L{i} {line}" for i, line in enumerate(log.splitlines(), 1))


def uses_full_ci_context(log):
    # Avoid making a full numbered copy of a large log just to measure it.
    return len(log) <= CI_FULL_TEXT_CHARS and len(number_lines(log)) <= CI_FULL_TEXT_CHARS


def prepare_ci_context(log):
    if uses_full_ci_context(log):
        evidence = [{"line": i, "text": line, "score": None}
                    for i, line in enumerate(log.splitlines(), 1)]
        return {"ci": True, "ci_route": "full", "ci_evidence": evidence}
    from guanwei.retrieval.ci_ranker import select_evidence
    return {"ci": True, "ci_route": "ranked", "ci_evidence": select_evidence(log)}
