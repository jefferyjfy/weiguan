"""Local binary logistic ranker. Runtime only needs the standard library."""
from bisect import bisect_right
from collections import Counter
from functools import lru_cache
import heapq
import json
import math
from pathlib import Path
import re

from guanwei.tools.log_search import EXCERPT_CHARS, excerpt_around

MODEL = Path(__file__).with_name("ci_weights.json")
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
SOURCE_EXT = r"(?:pyi?|go|java|kts?|scala|[cm]?jsx?|tsx?|c|cc|cxx|cpp|h|hpp|rs|rb|php|cs|pl|pm|sh|bash|swift|m|mm|exs?|erl|hs|lua|dart|groovy)"
PATTERNS = {
    "file_location": (
        rf"(?i)\.{SOURCE_EXT}(?::\d+|\(\d+|[\"'],\s*line \d+|:\[\d+)"
        r"|\bat [^\s]+ line \d+"
    ),
    "source_file": rf"(?i)\.(?:{SOURCE_EXT}|rst|md|toml|ya?ml|txt)\b",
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
    "env_setup": (
        r"(?i)^\s*(?:\[info\]\s*)?(?:collecting|downloading|installing|requirement already|"
        r"using cached|successfully installed|fetching|unpacking|setting up|cloning into|"
        r"resolving dependencies|npm (?:install|ci)\b|bundle install|##\[group\])"
    ),
    "wrapper_exit": (
        r"(?i)\b(?:g?make(?:\[\d+\])?:\s*\*\*\*|failed to execute goal|build failure|"
        r"command failed with exit code|done\.? your build exited|npm err!\s*(?:exit status|code elifecycle)|"
        r"process completed with exit code|the command .{0,300} exited with|travis_(?:fold|time):)"
        r"|\[error\]\s*(?:\[help\b|->\s*\[help\b)"
    ),
    "third_party_path": r"(?i)(?:site-packages[\\/]|node_modules[\\/]|[\\/]opt[\\/]hostedtoolcache[\\/]|[\\/]usr[\\/]lib[\\/])",
    "compiler_diag": (
        r"(?i)\b(?:fatal error|syntax error|compilation error|cannot find symbol|"
        r"undefined reference|undefined symbol|use of undeclared identifier|incompatible types|"
        r"error(?:\[E\d+\]| (?:CS|TS|C)\d+):)|:\d+(?::\d+)?:\s*(?:fatal |error|warning)"
    ),
    "test_fail": (
        r"(?i)(?:^\s*(?:--- FAIL:|FAIL(?:ED)?[ :]|not ok\b)|\[\s*FAILED\s*\]|"
        r"\b(?:failures?:\s*[1-9]|assertion(?:error|failed)|test panicked|panicked at))"
    ),
    "passed": r"(?i)\b(?:passed|skipped|success)\b",
    "progress": r"\.{6,}|\[\s*\d+%\]",
    "traceback": r"Traceback|most recent call",
}
REGEX = {name: re.compile(pattern) for name, pattern in PATTERNS.items()}
CONTEXT_FEATURES = ["template_rarity"]
NAMES = [*PATTERNS, "pos", *CONTEXT_FEATURES]
DIGITS = re.compile(r"\d+")
ANCHOR_MARKERS = ("exception", "rule_code", "file_location")
PREFIX_MARKERS = (*ANCHOR_MARKERS, "pytest_marker", "error", "failure", "assert",
                  "diagnostic", "style", "traceback")


def feature_rows(lines):
    """Yield physical line number, original text and v2 vector; context is local to one log."""
    total = len(lines)
    if not total:
        return

    # A per-call cache speeds up repeated build output without retaining tenant log text.
    @lru_cache(maxsize=4096)
    def parse(prefix):
        flags = tuple(int(bool(pattern.search(prefix))) for pattern in REGEX.values())
        return flags, DIGITS.sub("#", prefix.strip().casefold())

    rows = []
    counts = Counter()
    for number, line in enumerate(lines, 1):
        if line.strip() and not line.startswith("STEP "):
            flags, template = parse(line[:500])
            rows.append((number, line, flags, template))
            counts[template] += 1

    for number, line, flags, template in rows:
        pos = number / total
        yield number, line, [*flags, pos, 1 / math.log2(2 + counts[template])]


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
    for number, text, x in feature_rows(lines):
        key = text.strip()
        score = model["bias"] + sum(a * b for a, b in zip(x, model["weights"], strict=True))
        if key not in best or score > best[key][0]:
            best[key] = (score, number)
    return heapq.nlargest(k, best.values())


def _evidence_text(line, is_anchor):
    if len(line) <= EXCERPT_CHARS:
        return line
    excerpt = line[:EXCERPT_CHARS]
    if is_anchor and not any(REGEX[name].search(excerpt) for name in PREFIX_MARKERS):
        # Only the preview may look beyond the scoring prefix. Search bounded overlapping
        # slices so a late reference survives clipping without regex over the whole line.
        for offset in range(EXCERPT_CHARS // 2, len(line), EXCERPT_CHARS // 2):
            window = line[offset:offset + EXCERPT_CHARS]
            match = next((m for name in ANCHOR_MARKERS if (m := REGEX[name].search(window))), None)
            if match:
                end = offset + match.end()
                start = offset + match.start()
                if match.start() == 0 and offset and line[offset - 1].isalnum():
                    start = end - 1
                excerpt = excerpt_around(line, start, end)
                break
    return excerpt + " …[截断]"


def select_evidence(log):
    """Five distinct anchors plus adjacent lines and their step headers."""
    lines = [ANSI.sub("", line) for line in log.splitlines()]
    model = _read_model(MODEL.stat().st_mtime_ns)
    anchors = {n: round(score, 4) for score, n in ranked(lines, model)}
    return evidence_for_anchors(lines, anchors)


def evidence_for_anchors(lines, anchors):
    """Build the same initial ranked preview for production and offline comparisons."""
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
             "text": _evidence_text(lines[n-1], n in anchors)}
            for n in sorted(chosen)]
