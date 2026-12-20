"""Choose the same initial CI evidence for preview and formal diagnosis."""
from guanwei.config import CI_FULL_TEXT_CHARS
from guanwei.retrieval.log_denoiser import denoise_log


def number_lines(log):
    return "\n".join(f"L{i} {line}" for i, line in enumerate(log.splitlines(), 1))


def uses_full_ci_context(log):
    # Avoid making a full numbered copy of a large log just to measure it.
    return len(log) <= CI_FULL_TEXT_CHARS and len(number_lines(log)) <= CI_FULL_TEXT_CHARS


def prepare_ci_context(log, *, include_denoise=False):
    if uses_full_ci_context(log):
        evidence = [{"line": i, "text": line, "score": None}
                    for i, line in enumerate(log.splitlines(), 1)]
        result = {"ci": True, "ci_route": "full", "ci_evidence": evidence}
        if include_denoise:
            result["denoise"] = denoise_log(log)
        return result
    from guanwei.retrieval.ci_ranker import select_evidence
    result = {"ci": True, "ci_route": "ranked", "ci_evidence": select_evidence(log)}
    if include_denoise:
        result["denoise"] = denoise_log(log)
    return result


def prepare_denoised_ci_context(log):
    """Prepare CI context merged with Drain log template deduplication and stack extraction."""
    base = prepare_ci_context(log, include_denoise=True)
    denoise = base["denoise"]
    return {
        **base,
        "denoise_stats": denoise["stats"],
        "exception_blocks": denoise["exception_blocks"],
        "candidate_files": denoise["candidate_files"],
        "error_keywords": denoise["error_keywords"],
    }
