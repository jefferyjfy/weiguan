"""Local binary logistic ranker. Runtime only needs the standard library."""
from bisect import bisect_right
from functools import lru_cache
import heapq
import json
from pathlib import Path
import re

MODEL = Path(__file__).with_name("ci_weights.json")
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
PATTERNS = {
    "file_location": r"\.py(?:i)?[:(]\d+|\.py[\"'], line \d+",
    "source_file": r"\.(?:pyi?|js|rst|md|toml|ya?ml|txt)\b",
    "test_name": r"::|\btest_\w+",
    "rule_code": r"\b[A-Z]{1,4}\d{3,4}\b",
    "exception": r"\b\w+(?:Error|Exception)\b",
    "pytest_marker": r"^\s*(?:E\s+|>\s+|FAILED\s+|FAIL:|ERROR:)",
    "error": r"(?i)\b(?:error|fatal)\b",
    "failure": r"(?i)fail(?:ed|ure|ing)?",
    "assert": r"(?i)assert|expected|mismatch",
    "diagnostic": r"(?i)cannot|not (?:found|defined|used)|unused|missing|invalid|undefined|incorrect|no module",
    "style": r"(?i)reformat|would (?:change|fix)|incorrectly sorted|modified by this hook|rewriting|formatting",
    "diff": r"^(?:\+\+\+|--- |diff --git|@@ )",
    "hook": r"hook id:|\.{4,}Failed",
    "coverage": r"(?i)coverage|(?:\d+%.*\d+(?:-\d+)?)",
    "exit": r"(?i)exit(?:ed with)? code|process completed|child_process|command failed",
    "summary": r"(?i)\d+ (?:errors?|failed|passed|warnings?)\b",
    "warning": r"(?i)warning|deprecat",
    "setup": r"(?i)^(?:collecting|downloading|installing|requirement already|using cached|successfully|##\[group\])",
    "passed": r"(?i)\b(?:passed|skipped|success)\b",
    "progress": r"\.{6,}|\[\s*\d+%\]",
    "traceback": r"Traceback|most recent call",
}
REGEX = [re.compile(p) for p in PATTERNS.values()]
NAMES = [*PATTERNS, "position"]


def features(text, number, total):
    return [int(bool(p.search(text))) for p in REGEX] + [number / total]


def candidates(lines):
    for number, text in enumerate(lines, 1):
        if text.strip() and not text.startswith("STEP "):
            yield number, text


@lru_cache(maxsize=1)
def _read_model(mtime_ns):
    model = json.loads(MODEL.read_text(encoding="utf-8"))
    if model["features"] != NAMES or model["patterns"] != PATTERNS:
        raise ValueError("CI feature definitions changed, retrain the model")
    return model


def ranked(lines, model, k=5):
    # Duplicate lines across Python versions shouldn't consume the entire budget.
    best = {}
    for number, text in candidates(lines):
        key = text.strip()
        x = features(text, number, len(lines))
        score = model["bias"] + sum(a * b for a, b in zip(x, model["weights"], strict=True))
        if key not in best or score > best[key][0]:
            best[key] = (score, number)
    return heapq.nlargest(k, best.values())


def select_evidence(log):
    """Five distinct anchors plus adjacent lines and their step headers."""
    lines = [ANSI.sub("", line) for line in log.splitlines()]
    model = _read_model(MODEL.stat().st_mtime_ns)
    anchors = {n: round(score, 4) for score, n in ranked(lines, model)}
    headers = [n for n, s in enumerate(lines, 1) if s.startswith("STEP ")]
    chosen = set(anchors)
    for n in anchors:
        pos = bisect_right(headers, n)
        if pos:
            chosen.add(headers[pos - 1])
        for i in (n - 1, n + 1):
            if 0 < i <= len(lines) and not lines[i-1].startswith("STEP "):
                chosen.add(i)
    return [{"line": n, "score": anchors.get(n),
             "text": lines[n-1][:500] + (" …[截断]" if len(lines[n-1]) > 500 else "")}
            for n in sorted(chosen)]
