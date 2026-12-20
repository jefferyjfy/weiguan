"""Multi-language log template deduplication (Drain-style) and stack trace extraction.

Preserves 1-based physical line numbers (``L<n>``) identically to ``str.splitlines()``
so downstream ``read_log_window`` and ``search_logs`` calls align with zero line drift.
"""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, field
import re
from typing import Any

ANSI_ESCAPE_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|.\x08"
)

# Variable pre-masking patterns for Drain-style template normalization.
_TIMESTAMP_RE = re.compile(
    r"\b\d{4}[-/]\d{2}[-/]\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"
    r"|\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{1,2}\s+\d{2}:\d{2}:\d{2}\b"
    r"|\[\s*\d{2}:\d{2}:\d{2}(?:\.\d+)?\s*\]"
)
_URL_RE = re.compile(r"https?://[^\s\"')>\]]+")
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_HEX_RE = re.compile(
    r"\b0x[0-9a-fA-F]+\b|\b(?=[0-9a-fA-F]*\d)(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{8,64}\b"
)
_IP_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b")
_VER_RE = re.compile(r"\bv?\d+\.\d+(?:\.\d+)+(?:-[A-Za-z0-9._-]+)?\b")
_NUM_RE = re.compile(r"\b\d+(?:\.\d+)?(?:ns|us|ms|s|m|h|kb|mb|gb|tb|kib|mib|gib|b|%)?\b", re.I)

# Progress bars and repetitive build/service chatter.
_PROGRESS_OR_NOISE_RE = re.compile(
    r"(?i)(?:"
    r"^\s*$"
    r"|\[[=#>-]{3,}\s*\]|\|[█▉▊▋▌▍▎▏#=-]{3,}[- ]*\|"
    r"|\b\d{1,3}%\s*\|.*\|\s*\d+/\d+"
    r"|\bETA\s+\d{1,2}:\d{2}\b"
    r"|^\s*\[\s*\d{1,3}%\]\s+(?:Building|Built|Linking|Generating|Scanning)\b"
    r"|^\s*(?:\[info\]\s*)?(?:Collecting|Downloading|Using cached|Installing collected packages"
    r"|Requirement already satisfied|Successfully installed|Fetching|Unpacking"
    r"|Resolving deltas|Receiving objects|Pulling fs layer|Verifying Checksum"
    r"|Download complete|Pull complete|Already exists|Waiting)\b"
    r"|^\s*Digest:\s*sha256:[0-9a-f]{16,}"
    r"|^\s*npm\s+(?:http|verb|silly|timing|notice)\b"
    r"|^\s*\[INFO\]\s+(?:Downloading|Downloaded)\s+from\b"
    r"|^\s*(?:Compiling|Downloading|Downloaded|Locking|Adding)\s+[\w.-]+\s+v\d+\.\d+"
    r"|\.{8,}"
    r"|\bGET\s+/(?:healthz?|readyz?|livez?|metrics|ping)\s+HTTP/\d\.\d\"?\s+20\d\b"
    r"|\bheartbeat\s+(?:ok|success|passed)\b"
    r"|travis_(?:fold|time):(?:start|end):"
    r"|##\[(?:group|endgroup|debug)\]"
    r")"
)

_ROUTINE_INFO_RE = re.compile(
    r"(?i)(?:^\s*(?:\d{4}[-/]\d{2}[-/]\d{2}[^\s]*\s+)?(?:\[?(?:INFO|DEBUG|TRACE)\]?\b))"
)

_THIRD_PARTY_PATH_RE = re.compile(
    r"(?i)(?:site-packages[\\/]|dist-packages[\\/]|node_modules[\\/]"
    r"|[\\/]opt[\\/]hostedtoolcache[\\/]|[\\/]usr[\\/](?:lib|include|local)[\\/]"
    r"|cargo[\\/]registry[\\/]|pkg[\\/]mod[\\/]|java\.base/)"
)

# Multi-language stack trace & compiler diagnostic patterns.
_PY_TRACEBACK_HEAD_RE = re.compile(
    r"^\s*(?:Traceback \(most recent call last\):|"
    r"During handling of the above exception, another exception occurred:|"
    r"The above exception was the direct cause of the following exception:)"
)
_PY_FRAME_RE = re.compile(r'^\s*File "([^"]+)", line (\d+)(?:, in ([^\s,]+))?')
_PY_EXCEPTION_LINE_RE = re.compile(
    r"^\s*(?:E\s+)?([A-Za-z_][\w.]*(?:Error|Exception|Interrupt|SystemExit|KeyboardInterrupt))"
    r"(?::\s*(.+))?$"
)
_PYTEST_FAIL_RE = re.compile(
    r"^\s*(?:FAILED|ERROR)\s+([^\s:]+\.py)(?:::([^\s]+))?"
    r"|^([^\s:]+\.py):(\d+):\s*([A-Za-z_]\w*(?:Error|Exception)|in\s+\w+)"
)

_JAVA_HEADER_RE = re.compile(
    r"^(?:Exception in thread \"[^\"]+\"\s+|Caused by:\s+|Suppressed:\s+|\[ERROR\]\s+)?"
    r"([a-zA-Z_$][\w.$]*\.(?:[A-Z]\w*(?:Exception|Error|Throwable))|[A-Z]\w*(?:Exception|Error))"
    r"(?::\s*(.*))?$"
)
_JAVA_CAUSED_BY_RE = re.compile(r"^\s*(?:Caused by|Suppressed):\s+([\w.$]+)(?::\s*(.*))?$")
_JAVA_FRAME_RE = re.compile(
    r"^\s+at\s+([\w.$<>]+)\(([^():]+\.(?:java|kt|kts|scala)):(\d+)\)"
)
_JAVA_ANY_AT_RE = re.compile(r"^\s+(?:at\s+[\w.$<>/]+\([^)]*\)|\.\.\.\s+\d+\s+more\b)")
_JVM_COMPILER_RE = re.compile(
    r"^(?:\[ERROR\]\s+)?([^\s:\[]+\.(?:java|kt|kts|scala)):?\[?(\d+)[,:](\d+)\]?\s*(?:error:\s*)?(.+)"
)

_GO_PANIC_RE = re.compile(r"^(?:panic|fatal error):\s*(.+)")
_GO_GOROUTINE_RE = re.compile(r"^goroutine\s+\d+\s+\[[^\]]+\]:")
_GO_FRAME_FILE_RE = re.compile(r"^\s+([^\s:]+\.go):(\d+)(?:\s+\+0x[0-9a-fA-F]+)?\s*$")
_GO_TEST_OR_BUILD_RE = re.compile(
    r"^(?:---\s*FAIL:\s*(\S+)|(?:#\s+\S+)|([^\s:]+\.go):(\d+)(?::(\d+))?:\s*(.+))"
)

_RUST_ERR_HEAD_RE = re.compile(r"^error(?:\[(E\d{4})\])?:\s*(.+)")
_RUST_ARROW_RE = re.compile(r"^\s*-->\s*([^\s:]+\.rs):(\d+):(\d+)")
_RUST_PANIC_RE = re.compile(
    r"^thread\s+'[^']+'\s+panicked\s+at\s+(?:'[^']+',\s*)?([^\s:]+\.rs):(\d+):(\d+)"
)
_RUST_GUTTER_RE = re.compile(r"^\s*(?:\d*\s*\||=\s*(?:note|help):)")

_CPP_COMPILER_RE = re.compile(
    r"^([^\s:()]+\.(?:c|cc|cxx|cpp|h|hpp|hh|cu)):(\d+)(?::(\d+))?:\s*(fatal error|error):\s*(.+)"
)
_LINKER_ERR_RE = re.compile(
    r"(?i)(?:\bundefined reference to\s+[`'\"][^`'\"]+[`'\"]|\bld:\s+symbol\(s\)\s+not\s+found\b"
    r"|\bcollect2:\s+error:\s+ld returned\b)"
)
_CMAKE_ERR_RE = re.compile(r"^CMake Error(?: at ([^\s:]+):(\d+)\s*(?:\(([^)]+)\))?)?:")

_NODE_FRAME_RE = re.compile(
    r"^\s+at\s+(?:([^\s(]+)\s+\()?([^\s()]+\.(?:[cm]?[jt]sx?)):(\d+):(\d+)\)?"
)
_TS_COMPILER_RE = re.compile(
    r"^([^\s:(]+\.tsx?)(?:\((\d+),(\d+)\):\s*error\s+(TS\d+):\s*(.+)"
    r"|:(\d+):(\d+)\s*-\s*error\s+(TS\d+):\s*(.+))"
)

_GENERIC_HIGH_SIGNAL_RE = re.compile(
    r"(?i)(?:\b(?:FATAL|PANIC|CRITICAL|OOMKilled|OutOfMemoryError|Segmentation fault|core dumped"
    r"|deadlock detected|connection refused|pool exhausted|too many clients)\b"
    r"|^\s*(?:E\s+|ERROR[:\s]|\[ERROR\]|\*\*\s*ERROR\b)"
    r"|\b(?:502 Bad Gateway|503 Service Unavailable|504 Gateway Time-out)\b"
    r"|\b([A-Z]{1,4}\d{3,4})\b.*(?:unused|undefined|syntax|error|invalid)"
    r"|\b(?:Connection error|Connect timeout|ReadTimeout|ETIMEDOUT|ECONNREFUSED|EADDRINUSE)\b)"
)

# Universal compiler, linter, and scripting file:line[:col] diagnostics across languages.
_UNIVERSAL_FILE_DIAG_RE = re.compile(
    r"(?:"
    r"^\s*(?:\./|\.\./|/)?[A-Za-z0-9_./\\-]+\."
    r"(?:py|rb|pl|pm|t|lua|ex|exs|erl|hs|ml|php|ps1|psm1|sh|bash|zsh|vim|swift|m|cs|scala|kt|groovy|md|markdown|yml|yaml|json|toml|js|jsx|mjs|cjs|ts|tsx|vue|css|scss|less|c|cc|cpp|h|hpp|rs|go|java)"
    r":\s*\d+(?::\s*\d+)?(?:\s*[:\-]\s*|\s+[A-Z]{1,4}\d{2,4}\b|\s+(?:error|warning|fatal|Insert|Delete|Replace|Expected|Unexpected)\b)"
    r"|^\s*\[string\s+\"[^\"]+\"\]:\d+:"
    r"|^\s*At\s+[^\s:]+\.(?:ps1|psm1|psd1):\d+\s+char:\d+"
    r"|\bat\s+[A-Za-z0-9_./\\-]+\.(?:pl|pm|t|rb|lua|ps1|psm1)\s+line\s+\d+\b"
    r"|\bat\s+line\s+\d+,\s*column\s+\d+\b"
    r"|^\s+\d+:\d+\s+(?:error|fatal)\s+\S+"
    r")",
    re.IGNORECASE,
)

# Universal unit-test, TAP, xUnit, RSpec/Minitest, PHPUnit, ExUnit, Lua, and assertion failure markers.
_TEST_PROTOCOL_FAIL_RE = re.compile(
    r"(?:"
    r"^\s*stack traceback:\s*$"
    r"|^\s*\*\*\s*\([A-Z][\w.]*\)\s+"
    r"|^\s*(?:Failure|Failures|Error):\s*$"
    r"|^\s*\d+\)\s+[A-Za-z_][\w:\\#.]+"
    r"|\b(?:Failed asserting that|Minitest::Assertion|AssertionFailedError|ComparisonFailure)\b"
    r"|^not ok\s+\d+\b"
    r"|^#\s*Looks like your test (?:exited|failed)\b"
    r"|^Dubious,\s*test returned\s+[1-9]"
    r"|^\d{3}[+-]\s+\S+"
    r"|\bFAILURE!{2,}"
    r"|(?:^|\s{2,}|\t)FAIL(?:ED)?\s*$"
    r"|\bby\s+[\w./\\-]+:\s*line\s+\d+\s+failed\s+with\s+exit\s+code\s+[1-9]"
    r"|^\s*\d+\.\s+(?:30[1278]|40\d|50\d)\s+https?://"
    r")"
)

_NONZERO_EXIT_MARKER_RE = re.compile(
    r"(?i)(?:exited with (?:code |status )?[1-9]\d*|exit(?:ed)? (?:code|status)[:=\s]+[1-9]\d*"
    r"|g?make(?:\[\d+\])?:\s*\*\*\*.*Error\s+[1-9]|ERROR:\s*Job failed)"
)

_ZERO_FAIL_SUMMARY_RE = re.compile(r"(?i)\b0\s+(?:failures?|failed|errors?)\b")

_WRAPPER_EXIT_ONLY_RE = re.compile(
    r"(?i)(?:process completed with exit code|command failed with exit code"
    r"|The command\s+\".*\"\s+exited with"
    r"|g?make(?:\[\d+\])?:\s*\*\*\*|##\[error\]process completed)"
)

_RULE_OR_ERRCODE_RE = re.compile(
    r"\b(?:E\d{4}|TS\d{4}|F\d{3,4}|C\d{4}|SQLSTATE\s+[0-9A-Z]{5}|ORA-\d{5}|ERR_[A-Z0-9_]+)\b"
)
_EXCEPTION_NAME_RE = re.compile(
    r"\b([A-Z][A-Za-z0-9_]*(?:Error|Exception|Fault|Panic|Timeout|Violation|Deadlock))\b"
)
_TOKEN_COUNT_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]|[^\sA-Za-z0-9_\u4e00-\u9fff]")


def strip_ansi(text: str) -> str:
    """Remove ANSI terminal control sequences and backspace overwrites without altering lines."""
    if "\x1b" not in text and "\x08" not in text:
        return text
    return ANSI_ESCAPE_RE.sub("", text)


def estimate_tokens(text: str) -> int:
    """Deterministic local token estimator approximating cl100k/o200k BPE token counts."""
    if not text:
        return 0
    # Split into alphanumeric words, CJK characters, and punctuation symbols.
    # Long words/paths average ~1.35 subword tokens per token chunk.
    raw_chunks = _TOKEN_COUNT_RE.findall(text)
    extra = sum((len(chunk) - 1) // 6 for chunk in raw_chunks if len(chunk) > 6)
    return len(raw_chunks) + extra


def mask_variables(line: str) -> str:
    """Normalize volatile variable tokens before Drain tree clustering."""
    s = line.strip()
    if not s:
        return ""
    s = _TIMESTAMP_RE.sub("<TIME>", s)
    s = _URL_RE.sub("<URL>", s)
    s = _UUID_RE.sub("<UUID>", s)
    s = _IP_RE.sub("<IP>", s)
    s = _HEX_RE.sub("<HEX>", s)
    s = _VER_RE.sub("<VER>", s)
    s = _NUM_RE.sub("<NUM>", s)
    return s


@dataclass
class DrainCluster:
    cluster_id: int
    template_tokens: list[str]
    count: int = 0
    first_line: int = 0
    last_line: int = 0
    sample_lines: list[int] = field(default_factory=list)

    @property
    def template(self) -> str:
        return " ".join(self.template_tokens)


class DrainTemplateMiner:
    """Pure-Python Drain fixed-depth prefix tree log template miner."""

    def __init__(self, *, depth: int = 4, sim_th: float = 0.55, max_children: int = 100) -> None:
        self.depth = max(3, depth)
        self.sim_th = sim_th
        self.max_children = max_children
        self._root: dict[int, dict[str, Any]] = {}
        self.clusters: list[DrainCluster] = []
        self._exact_cache: dict[str, DrainCluster] = {}

    @staticmethod
    def _is_variable_token(token: str) -> bool:
        return token.startswith("<") and token.endswith(">") or any(ch.isdigit() for ch in token)

    def add_line(self, line_no: int, clean_line: str) -> DrainCluster:
        masked = mask_variables(clean_line[:400])
        cached = self._exact_cache.get(masked)
        if cached is not None:
            cached.count += 1
            cached.last_line = line_no
            if len(cached.sample_lines) < 2:
                cached.sample_lines.append(line_no)
            return cached

        tokens = masked.split()
        if not tokens:
            tokens = ["<EMPTY>"]
        if len(tokens) > 36:
            tokens = [*tokens[:35], "<TAIL>"]

        length_key = len(tokens)
        node = self._root.setdefault(length_key, {})
        max_prefix = min(self.depth - 2, len(tokens))
        for idx in range(max_prefix):
            tok = tokens[idx]
            key = "<*>" if self._is_variable_token(tok) else tok.casefold()
            if key not in node:
                if len(node) >= self.max_children:
                    key = "<*>"
                node.setdefault(key, {})
            node = node[key]

        leaf_clusters: list[DrainCluster] = node.setdefault("_clusters", [])
        best_cluster: DrainCluster | None = None
        best_sim = -1.0
        for cluster in leaf_clusters:
            matches = sum(
                1
                for t1, t2 in zip(cluster.template_tokens, tokens)
                if t1 == t2 or t1 == "<*>"
            )
            sim = matches / length_key
            if sim > best_sim:
                best_sim = sim
                best_cluster = cluster

        if best_cluster is not None and best_sim >= self.sim_th:
            for i, (t1, t2) in enumerate(zip(best_cluster.template_tokens, tokens)):
                if t1 != t2 and t1 != "<*>":
                    best_cluster.template_tokens[i] = "<*>"
            best_cluster.count += 1
            best_cluster.last_line = line_no
            if len(best_cluster.sample_lines) < 2:
                best_cluster.sample_lines.append(line_no)
            if len(self._exact_cache) < 8192:
                self._exact_cache[masked] = best_cluster
            return best_cluster

        cluster = DrainCluster(
            cluster_id=len(self.clusters) + 1,
            template_tokens=list(tokens),
            count=1,
            first_line=line_no,
            last_line=line_no,
            sample_lines=[line_no],
        )
        leaf_clusters.append(cluster)
        self.clusters.append(cluster)
        if len(self._exact_cache) < 8192:
            self._exact_cache[masked] = cluster
        return cluster


def _is_high_signal_line(line: str) -> bool:
    if not line or len(line) < 3:
        return False
    return bool(
        _PY_TRACEBACK_HEAD_RE.search(line)
        or _PY_FRAME_RE.search(line)
        or _PY_EXCEPTION_LINE_RE.search(line)
        or _PYTEST_FAIL_RE.search(line)
        or _JAVA_CAUSED_BY_RE.search(line)
        or _JAVA_FRAME_RE.search(line)
        or _JVM_COMPILER_RE.search(line)
        or _GO_PANIC_RE.search(line)
        or _GO_GOROUTINE_RE.search(line)
        or _RUST_ERR_HEAD_RE.search(line)
        or _RUST_ARROW_RE.search(line)
        or _RUST_PANIC_RE.search(line)
        or _CPP_COMPILER_RE.search(line)
        or _LINKER_ERR_RE.search(line)
        or _CMAKE_ERR_RE.search(line)
        or _NODE_FRAME_RE.search(line)
        or _TS_COMPILER_RE.search(line)
        or _UNIVERSAL_FILE_DIAG_RE.search(line)
        or (_TEST_PROTOCOL_FAIL_RE.search(line) and not _ZERO_FAIL_SUMMARY_RE.search(line))
        or _GENERIC_HIGH_SIGNAL_RE.search(line)
    )


def is_noise_or_progress_line(clean_line: str) -> bool:
    """Return True if the line is an ANSI/progress bar or routine build/healthcheck noise."""
    if not clean_line.strip():
        return True
    probe = clean_line[:450]
    if _is_high_signal_line(probe):
        return False
    return bool(_PROGRESS_OR_NOISE_RE.search(probe))


def _is_indented_or_continuation(line: str) -> bool:
    if not line:
        return False
    if line[0] in (" ", "\t"):
        return True
    return bool(
        _RUST_GUTTER_RE.match(line)
        or _JAVA_CAUSED_BY_RE.match(line)
        or _PY_TRACEBACK_HEAD_RE.match(line)
        or line.startswith(("E ", "> ", "Caused by:", "Suppressed:", "|", "^"))
    )


def _detect_anchor(lines: list[str], idx: int) -> tuple[str, str] | None:
    """Detect if 0-based ``idx`` starts or anchors a multi-language exception/error block."""
    line = lines[idx][:600]
    stripped = line.strip()
    if not stripped:
        return None

    # 1. Python Traceback / Pytest
    if _PY_TRACEBACK_HEAD_RE.match(line):
        return ("python", "Python Traceback")
    if _PYTEST_FAIL_RE.match(line):
        return ("python", stripped[:120])
    if (m := _PY_EXCEPTION_LINE_RE.match(line)) and (
        idx > 0 and (_PY_FRAME_RE.match(lines[idx - 1]) or lines[idx - 1].lstrip().startswith((">", "E ")))
        or ":" in stripped
    ):
        exc_name = m.group(1)
        if not exc_name.endswith("Warning"):
            return ("python", stripped[:120])

    # 2. Java / JVM (with nested Caused by)
    if _JAVA_CAUSED_BY_RE.match(line):
        return ("java", stripped[:120])
    if _JVM_COMPILER_RE.match(line):
        return ("java", stripped[:120])
    if _JAVA_HEADER_RE.match(line) and idx + 1 < len(lines) and _JAVA_ANY_AT_RE.match(lines[idx + 1]):
        return ("java", stripped[:120])

    # 3. Go panic / goroutine / test / compiler
    if _GO_PANIC_RE.match(line) or _GO_GOROUTINE_RE.match(line):
        return ("go", stripped[:120])
    if (gm := _GO_TEST_OR_BUILD_RE.match(line)) and (gm.group(1) or gm.group(2)):
        return ("go", stripped[:120])

    # 4. Rust / C++ / CMake
    if _RUST_ERR_HEAD_RE.match(line) or _RUST_PANIC_RE.match(line):
        return ("rust", stripped[:120])
    if _CPP_COMPILER_RE.match(line) or _LINKER_ERR_RE.search(line):
        return ("cpp", stripped[:120])
    if _CMAKE_ERR_RE.match(line):
        return ("cmake", stripped[:120])

    # 5. Node.js / TypeScript
    if _TS_COMPILER_RE.match(line):
        return ("typescript", stripped[:120])
    if idx + 1 < len(lines) and _NODE_FRAME_RE.match(lines[idx + 1]):
        return ("javascript", stripped[:120])
    if _NODE_FRAME_RE.match(line):
        return ("javascript", stripped[:120])

    # 6. Universal compiler / linter file:line diagnostics & unit-test / TAP / assertion protocols
    if _UNIVERSAL_FILE_DIAG_RE.search(line):
        # Include preceding filename header line for indented ESLint/style diagnostics (e.g. "  12:2  error ...")
        return ("diagnostic", stripped[:120])
    if _TEST_PROTOCOL_FAIL_RE.search(line) and not _ZERO_FAIL_SUMMARY_RE.search(line) and not _WRAPPER_EXIT_ONLY_RE.search(line):
        return ("test_failure", stripped[:120])

    # 7. Generic high-severity operational error (excluding wrapper exit noise)
    if _GENERIC_HIGH_SIGNAL_RE.search(line) and not _WRAPPER_EXIT_ONLY_RE.search(line):
        return ("generic", stripped[:120])

    return None


def _expand_block(lines: list[str], start_idx: int, language: str) -> tuple[int, int, list[int]]:
    """Expand 2 lines before and 6~10+ adaptive continuation lines after ``start_idx``.

    Follows Python Traceback bottom lines, Java nested ``Caused by:`` chains, Go goroutine
    frames, C++/Rust compiler gutter snippets, and Node/TS stack frames while trimming
    excessive middle third-party frames without losing physical line numbers.
    """
    n_total = len(lines)
    pre_start = max(0, start_idx - 2)
    cur = start_idx + 1
    max_scan = min(n_total, start_idx + 120)

    if language == "python":
        while cur < max_scan:
            ln = lines[cur]
            if (
                _PY_FRAME_RE.match(ln)
                or _PY_TRACEBACK_HEAD_RE.match(ln)
                or _PY_EXCEPTION_LINE_RE.match(ln)
                or ln.startswith(("  ", "\t", "E ", "> "))
                or (not ln.strip() and cur + 1 < max_scan and _PY_TRACEBACK_HEAD_RE.match(lines[cur + 1]))
            ):
                cur += 1
                # Stop shortly after terminal exception unless another chained traceback immediately follows
                if _PY_EXCEPTION_LINE_RE.match(ln) and not ln.lstrip().startswith("File "):
                    if cur < max_scan and (
                        _PY_TRACEBACK_HEAD_RE.match(lines[cur])
                        or (not lines[cur].strip() and cur + 1 < max_scan and _PY_TRACEBACK_HEAD_RE.match(lines[cur + 1]))
                    ):
                        continue
                    # Include up to 2 trailing indented detail lines of a multiline exception
                    extra = 0
                    while cur < max_scan and extra < 3 and lines[cur].startswith(("  ", "\t", "E ")):
                        cur += 1
                        extra += 1
                    break
            else:
                break
        post_end = max(min(n_total, start_idx + 7), cur)

    elif language == "java":
        while cur < max_scan:
            ln = lines[cur]
            if (
                _JAVA_ANY_AT_RE.match(ln)
                or _JAVA_CAUSED_BY_RE.match(ln)
                or _JAVA_HEADER_RE.match(ln) and cur + 1 < max_scan and _JAVA_ANY_AT_RE.match(lines[cur + 1])
                or ln.startswith((" ", "\t")) and not is_noise_or_progress_line(ln)
            ):
                cur += 1
            else:
                break
        post_end = max(min(n_total, start_idx + 7), cur)

    elif language == "go":
        while cur < max_scan:
            ln = lines[cur]
            if (
                _GO_GOROUTINE_RE.match(ln)
                or _GO_FRAME_FILE_RE.match(ln)
                or ln.startswith(("\t", "  "))
                or (not ln.strip() and cur + 1 < max_scan and _GO_GOROUTINE_RE.match(lines[cur + 1]))
                or (cur + 1 < max_scan and _GO_FRAME_FILE_RE.match(lines[cur + 1]))
            ):
                cur += 1
            else:
                break
        post_end = max(min(n_total, start_idx + 9), cur)

    elif language in ("rust", "cpp", "cmake"):
        while cur < max_scan and cur - start_idx < 16:
            ln = lines[cur]
            if (
                _RUST_ARROW_RE.match(ln)
                or _RUST_GUTTER_RE.match(ln)
                or _is_indented_or_continuation(ln)
                or ln.lstrip().startswith(("note:", "help:", "^", "~"))
            ):
                cur += 1
            else:
                break
        post_end = max(min(n_total, start_idx + 7), cur)

    elif language in ("javascript", "typescript"):
        while cur < max_scan:
            ln = lines[cur]
            if _NODE_FRAME_RE.match(ln) or _JAVA_CAUSED_BY_RE.match(ln) or (
                ln.startswith(("    ", "\t")) and not is_noise_or_progress_line(ln)
            ):
                cur += 1
            else:
                break
        post_end = max(min(n_total, start_idx + 8), cur)

    else:
        # Generic high-severity anchor: adaptive 6~10 non-noise continuation lines
        steps = 0
        while cur < n_total and steps < 10:
            ln = lines[cur]
            if _is_indented_or_continuation(ln):
                cur += 1
                steps += 1
            elif steps < 6 and not is_noise_or_progress_line(ln):
                cur += 1
                steps += 1
            else:
                break
        post_end = cur

    # Trim noisy blank/progress lines at the outer edges and prune excessive third-party middle frames
    raw_indices = [
        i for i in range(pre_start, min(n_total, post_end))
        if lines[i].strip() and not (i != start_idx and is_noise_or_progress_line(lines[i]))
    ]
    if len(raw_indices) > 22:
        # Keep top 4 lines, every user-code / Caused-by / Traceback / terminal line, and bottom 6 lines
        head_set = set(raw_indices[:4])
        tail_set = set(raw_indices[-6:])
        picked: list[int] = []
        for i in raw_indices:
            ln = lines[i]
            is_third_party = bool(_THIRD_PARTY_PATH_RE.search(ln))
            is_structural = bool(
                _PY_TRACEBACK_HEAD_RE.match(ln)
                or _PY_EXCEPTION_LINE_RE.match(ln)
                or _JAVA_CAUSED_BY_RE.match(ln)
                or _GO_PANIC_RE.match(ln)
                or _GO_GOROUTINE_RE.match(ln)
            )
            if i in head_set or i in tail_set or is_structural or not is_third_party:
                picked.append(i)
        raw_indices = picked[:32]

    if not raw_indices:
        raw_indices = [start_idx]
    return raw_indices[0] + 1, raw_indices[-1] + 1, [i + 1 for i in raw_indices]


def _normalize_extracted_path(raw_path: str) -> str | None:
    cleaned = raw_path.strip().strip("\"',()[]")
    if not cleaned or cleaned.startswith("<") or "://" in cleaned:
        return None
    cleaned = cleaned.replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned or None


def extract_candidate_files(clean_lines: list[str], target_line_numbers: list[int] | None = None) -> list[dict[str, Any]]:
    """Extract candidate source file locations, ranking user repository files ahead of third-party libs."""
    indices = [n - 1 for n in target_line_numbers] if target_line_numbers else list(range(len(clean_lines)))
    found: list[dict[str, Any]] = []
    seen: set[tuple[str, int | None]] = set()

    patterns: list[tuple[str, re.Pattern[str], int, int | None, int | None]] = [
        ("python", _PY_FRAME_RE, 1, 2, 3),
        ("java", _JAVA_FRAME_RE, 2, 3, 1),
        ("java", _JVM_COMPILER_RE, 1, 2, None),
        ("go", _GO_FRAME_FILE_RE, 1, 2, None),
        ("rust", _RUST_ARROW_RE, 1, 2, None),
        ("rust", _RUST_PANIC_RE, 1, 2, None),
        ("cpp", _CPP_COMPILER_RE, 1, 2, None),
        ("cmake", _CMAKE_ERR_RE, 1, 2, 3),
        ("javascript", _NODE_FRAME_RE, 2, 3, 1),
    ]

    for idx in indices:
        if not (0 <= idx < len(clean_lines)):
            continue
        line = clean_lines[idx][:600]
        log_line = idx + 1

        # TypeScript has two alternative capture layouts
        ts_m = _TS_COMPILER_RE.match(line)
        if ts_m:
            path = _normalize_extracted_path(ts_m.group(1))
            src_line = int(ts_m.group(2) or ts_m.group(6))
            code = ts_m.group(4) or ts_m.group(8)
            if path and (path, src_line) not in seen:
                seen.add((path, src_line))
                found.append({
                    "path": path,
                    "source_line": src_line,
                    "log_line": log_line,
                    "language": "typescript",
                    "symbol": code,
                    "third_party": bool(_THIRD_PARTY_PATH_RE.search(path)),
                })
            continue

        # Pytest failure / file:line
        py_m = _PYTEST_FAIL_RE.match(line)
        if py_m:
            raw_p = py_m.group(1) or py_m.group(3)
            path = _normalize_extracted_path(raw_p) if raw_p else None
            src_line = int(py_m.group(4)) if py_m.group(4) else None
            sym = py_m.group(2) or py_m.group(5)
            if path and (path, src_line) not in seen:
                seen.add((path, src_line))
                found.append({
                    "path": path,
                    "source_line": src_line,
                    "log_line": log_line,
                    "language": "python",
                    "symbol": sym,
                    "third_party": bool(_THIRD_PARTY_PATH_RE.search(path)),
                })
            continue

        # Go build / test file:line
        go_m = _GO_TEST_OR_BUILD_RE.match(line)
        if go_m and go_m.group(2):
            path = _normalize_extracted_path(go_m.group(2))
            src_line = int(go_m.group(3))
            if path and (path, src_line) not in seen:
                seen.add((path, src_line))
                found.append({
                    "path": path,
                    "source_line": src_line,
                    "log_line": log_line,
                    "language": "go",
                    "symbol": None,
                    "third_party": bool(_THIRD_PARTY_PATH_RE.search(path)),
                })
            continue

        matched = False
        for lang, pat, path_grp, line_grp, sym_grp in patterns:
            m = pat.match(line)
            if not m or not m.group(path_grp):
                continue
            path = _normalize_extracted_path(m.group(path_grp))
            if not path:
                continue
            src_line = int(m.group(line_grp)) if (line_grp and m.group(line_grp)) else None
            symbol = m.group(sym_grp) if (sym_grp and m.group(sym_grp)) else None
            if (path, src_line) not in seen:
                seen.add((path, src_line))
                # For Go, previous line often holds the function symbol
                if lang == "go" and symbol is None and idx > 0:
                    prev = clean_lines[idx - 1].strip()
                    if prev and not prev.startswith("goroutine "):
                        symbol = prev.split("(")[0][:120]
                found.append({
                    "path": path,
                    "source_line": src_line,
                    "log_line": log_line,
                    "language": lang,
                    "symbol": symbol,
                    "third_party": bool(_THIRD_PARTY_PATH_RE.search(path)),
                })
            matched = True
            break

        if not matched:
            # Generic fallback for src/foo.ext:42 or "at foo.pl line 42" or "At build.psm1:2038"
            gen_m = re.search(
                r"(?<![A-Za-z0-9_:/])([A-Za-z0-9_./\\-]+\."
                r"(?:py|go|java|kt|scala|rs|c|cc|cpp|h|hpp|ts|tsx|js|jsx|mjs|cjs|rb|pl|pm|t|lua|ex|exs|erl|hs|php|ps1|psm1|sh|md|markdown))"
                r"(?::\s*|\s+line\s+)(\d+)\b",
                line,
            )
            if gen_m:
                path = _normalize_extracted_path(gen_m.group(1))
                src_line = int(gen_m.group(2))
                if path and (path, src_line) not in seen:
                    seen.add((path, src_line))
                    found.append({
                        "path": path,
                        "source_line": src_line,
                        "log_line": log_line,
                        "language": "generic",
                        "symbol": None,
                        "third_party": bool(_THIRD_PARTY_PATH_RE.search(path)),
                    })

    # Prioritize user repository files over third-party dependencies, and later (innermost) frames first
    user_files = [item for item in reversed(found) if not item["third_party"]]
    third_party_files = [item for item in reversed(found) if item["third_party"]]
    return [*user_files, *third_party_files][:15]


def extract_error_keywords(clean_lines: list[str], target_line_numbers: list[int]) -> list[str]:
    """Extract concise exception symbols, rule codes, and failure signatures for knowledge search."""
    keywords: list[str] = []
    seen: set[str] = set()

    def _add(term: str) -> None:
        t = term.strip()
        key = t.casefold()
        if len(t) >= 3 and key not in seen:
            seen.add(key)
            keywords.append(t)

    for line_no in target_line_numbers:
        if not (1 <= line_no <= len(clean_lines)):
            continue
        text = clean_lines[line_no - 1][:500]
        for code in _RULE_OR_ERRCODE_RE.findall(text):
            _add(code)
        for exc in _EXCEPTION_NAME_RE.findall(text):
            if not exc.endswith("Warning"):
                _add(exc)
        lower = text.casefold()
        for phrase in (
            "deadlock detected",
            "connection pool",
            "too many clients",
            "connection refused",
            "oomkilled",
            "out of memory",
            "undefined reference",
            "cannot find symbol",
            "502 bad gateway",
            "504 gateway time-out",
            "segmentation fault",
            "panic",
        ):
            if phrase in lower:
                _add(phrase)
    return keywords[:12]


def denoise_log(
    log: str,
    *,
    max_blocks: int = 8,
    max_template_samples: int = 1,
    max_excerpt_chars: int = 500,
) -> dict[str, Any]:
    """Cluster repetitive log templates (Drain) and extract multi-language exception stacks.

    100% preserves 1-based physical line numbers (``L<n>``) matching ``log.splitlines()``.
    """
    raw_lines = log.splitlines()
    total_lines = len(raw_lines)
    if total_lines == 0:
        return {
            "denoised_log": "",
            "retained_lines": [],
            "exception_blocks": [],
            "candidate_files": [],
            "error_keywords": [],
            "template_summary": [],
            "stats": {
                "raw_line_count": 0,
                "retained_line_count": 0,
                "filtered_line_ratio": 0.0,
                "raw_estimated_tokens": 0,
                "denoised_estimated_tokens": 0,
                "token_reduction_ratio": 0.0,
                "template_clusters": 0,
                "folded_duplicate_lines": 0,
                "noise_lines_dropped": 0,
            },
        }

    clean_lines = [strip_ansi(line) for line in raw_lines]
    step_headers = [i + 1 for i, s in enumerate(clean_lines) if s.startswith("STEP ")]

    miner = DrainTemplateMiner()
    line_cluster_ids: list[int] = [0] * total_lines
    noise_flags: list[bool] = [False] * total_lines
    noise_dropped = 0

    for idx, clean in enumerate(clean_lines):
        if clean.startswith("STEP "):
            continue
        if is_noise_or_progress_line(clean):
            noise_flags[idx] = True
            noise_dropped += 1
            continue
        cluster = miner.add_line(idx + 1, clean)
        line_cluster_ids[idx] = cluster.cluster_id

    cluster_by_id = {c.cluster_id: c for c in miner.clusters}

    # Pass 2: Collect all candidate multi-language exception / diagnostic blocks across the log,
    # keeping both earliest and latest (tail-fatal) sample per Drain cluster so early warnings
    # never mask the fatal error near the end of the build, then rank blocks by severity & tail proximity.
    raw_candidates: list[tuple[int, str, str, int]] = []
    scan_covered = -1
    for idx in range(total_lines):
        if idx <= scan_covered or noise_flags[idx]:
            continue
        detected = _detect_anchor(clean_lines, idx)
        if detected is None:
            continue
        language, summary = detected
        start_ln, end_ln, _ = _expand_block(clean_lines, idx, language)
        scan_covered = max(scan_covered, min(idx + 3, end_ln - 1))
        raw_candidates.append((idx, language, summary, line_cluster_ids[idx]))

    # Keep first sample + last (tail-most) sample for each repeated template cluster
    by_cid: dict[int, list[int]] = {}
    for pos, (_, _, _, cid) in enumerate(raw_candidates):
        if cid:
            by_cid.setdefault(cid, []).append(pos)
    allowed_positions: set[int] = set()
    for pos, (_, _, _, cid) in enumerate(raw_candidates):
        if not cid:
            allowed_positions.add(pos)
            continue
        positions = by_cid[cid]
        if pos in positions[:max_template_samples] or pos == positions[-1]:
            allowed_positions.add(pos)

    all_blocks: list[dict[str, Any]] = []
    covered_until = -1
    for pos, (idx, language, summary, _) in enumerate(raw_candidates):
        if pos not in allowed_positions or idx <= covered_until:
            continue
        start_ln, end_ln, block_line_nos = _expand_block(clean_lines, idx, language)
        covered_until = max(covered_until, end_ln - 1)
        all_blocks.append({
            "language": language,
            "anchor_line": idx + 1,
            "start_line": start_ln,
            "end_line": end_ln,
            "summary": summary,
            "line_nos": block_line_nos,
            "lines": [
                {"line": n, "text": clean_lines[n - 1][:max_excerpt_chars]}
                for n in block_line_nos
            ],
        })

    def _block_priority(block: dict[str, Any]) -> float:
        rel_pos = block["end_line"] / max(1, total_lines)
        recency_score = 3.2 * (rel_pos ** 1.4)
        lang = block["language"]
        lang_score = 2.0 if lang in {
            "python", "java", "go", "rust", "cpp", "cmake", "typescript", "javascript", "test_failure"
        } else (1.5 if lang == "diagnostic" else 1.0)
        text_blob = "\n".join(item["text"] for item in block["lines"])
        has_user_file = any(
            not c["third_party"]
            for c in extract_candidate_files(clean_lines, block["line_nos"])
        )
        fatal_bonus = 0.8 if re.search(
            r"(?i)\b(?:Traceback|Exception|Error|FAIL|FAILED|Failure|panic|fatal|Assertion|not ok|exited with [1-9])\b",
            text_blob,
        ) else 0.0
        return recency_score + lang_score + (0.9 if has_user_file else 0.0) + fatal_bonus

    ranked_blocks = sorted(all_blocks, key=_block_priority, reverse=True)
    selected_blocks = ranked_blocks[:max(max_blocks, 10)]

    chosen_lines: set[int] = set()
    for block in selected_blocks:
        if step_headers:
            pos = bisect_right(step_headers, block["start_line"])
            if pos:
                chosen_lines.add(step_headers[pos - 1])
        chosen_lines.update(block["line_nos"])

    exception_blocks: list[dict[str, Any]] = [
        {k: v for k, v in b.items() if k != "line_nos"}
        for b in ranked_blocks[:max_blocks]
    ]

    # Pre-exit failing-step tail backtracking window: when no block was anchored in the
    # bottom 18% of the log (e.g. custom shell checks, bundle size assertions, DSL runners),
    # capture up to 10 non-noise lines immediately preceding the last non-zero exit marker or EOF.
    has_tail_anchor = any(b["end_line"] >= int(total_lines * 0.82) for b in selected_blocks)
    if not has_tail_anchor and total_lines <= 8000:
        exit_anchor = total_lines
        for rev_idx in range(total_lines - 1, max(-1, total_lines - 160), -1):
            if _NONZERO_EXIT_MARKER_RE.search(clean_lines[rev_idx]):
                exit_anchor = rev_idx + 1
                break
        tail_picked: list[int] = []
        scan_idx = min(total_lines - 1, exit_anchor - 1)
        while scan_idx >= 0 and len(tail_picked) < 10 and (exit_anchor - scan_idx) <= 90:
            ln_txt = clean_lines[scan_idx]
            if (
                ln_txt.strip()
                and not ln_txt.startswith("STEP ")
                and not noise_flags[scan_idx]
                and not _WRAPPER_EXIT_ONLY_RE.search(ln_txt)
                and not _ROUTINE_INFO_RE.match(ln_txt)
            ):
                tail_picked.append(scan_idx + 1)
            scan_idx -= 1
        if tail_picked:
            tail_picked.reverse()
            chosen_lines.update(tail_picked)
            if step_headers:
                pos = bisect_right(step_headers, tail_picked[0])
                if pos:
                    chosen_lines.add(step_headers[pos - 1])
            if len(exception_blocks) < max_blocks:
                exception_blocks.append({
                    "language": "tail_context",
                    "anchor_line": tail_picked[-1],
                    "start_line": tail_picked[0],
                    "end_line": tail_picked[-1],
                    "summary": clean_lines[tail_picked[-1] - 1].strip()[:120],
                    "lines": [
                        {"line": n, "text": clean_lines[n - 1][:max_excerpt_chars]}
                        for n in tail_picked
                    ],
                })

    # Fallback when a log still has no retained lines: keep rare Drain template representatives
    if not chosen_lines:
        rare_clusters = sorted(
            (
                c for c in miner.clusters
                if not _ROUTINE_INFO_RE.match(clean_lines[c.first_line - 1])
            ),
            key=lambda c: (c.count, -c.last_line),
        )
        if not rare_clusters:
            rare_clusters = sorted(miner.clusters, key=lambda c: (c.count, -c.last_line))
        for cluster in rare_clusters[:6]:
            chosen_lines.add(cluster.last_line)
            if step_headers:
                pos = bisect_right(step_headers, cluster.last_line)
                if pos:
                    chosen_lines.add(step_headers[pos - 1])

    sorted_retained_nos = sorted(chosen_lines)
    retained_lines = [
        {
            "line": n,
            "text": clean_lines[n - 1][:max_excerpt_chars],
            "truncated": len(clean_lines[n - 1]) > max_excerpt_chars,
        }
        for n in sorted_retained_nos
    ]

    # Top folded high-frequency templates summary (gives structural awareness at near-zero token cost)
    folded_duplicate_lines = sum(max(0, c.count - 1) for c in miner.clusters)
    heavy_clusters = sorted(
        (c for c in miner.clusters if c.count >= 5),
        key=lambda c: c.count,
        reverse=True,
    )[:5]
    template_summary = [
        {
            "cluster_id": c.cluster_id,
            "count": c.count,
            "first_line": c.first_line,
            "last_line": c.last_line,
            "template": c.template[:180],
        }
        for c in heavy_clusters
    ]

    denoised_log = "\n".join(f"L{item['line']} {item['text']}" for item in retained_lines)

    raw_tokens = estimate_tokens(log)
    denoised_tokens = estimate_tokens(denoised_log)
    filtered_line_ratio = round(max(0.0, 1.0 - (len(retained_lines) / total_lines)), 4)
    token_reduction_ratio = (
        round(max(0.0, 1.0 - (denoised_tokens / raw_tokens)), 4) if raw_tokens > 0 else 0.0
    )

    candidate_files = extract_candidate_files(clean_lines, sorted_retained_nos)
    if not candidate_files:
        candidate_files = extract_candidate_files(clean_lines)
    error_keywords = extract_error_keywords(clean_lines, sorted_retained_nos)

    return {
        "denoised_log": denoised_log,
        "retained_lines": retained_lines,
        "exception_blocks": exception_blocks,
        "candidate_files": candidate_files,
        "error_keywords": error_keywords,
        "template_summary": template_summary,
        "stats": {
            "raw_line_count": total_lines,
            "retained_line_count": len(retained_lines),
            "filtered_line_ratio": filtered_line_ratio,
            "raw_estimated_tokens": raw_tokens,
            "denoised_estimated_tokens": denoised_tokens,
            "token_reduction_ratio": token_reduction_ratio,
            "template_clusters": len(miner.clusters),
            "folded_duplicate_lines": folded_duplicate_lines,
            "noise_lines_dropped": noise_dropped,
        },
    }
