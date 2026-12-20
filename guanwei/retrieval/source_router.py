"""Three-way authoritative data source router and vector ingestion gate.

Splits diagnostic retrieval into three isolated data paths to eliminate stale
source-code pollution in vector indexes:
1. Real-time service / incident / task status -> PostgreSQL / runtime status store
2. Latest source code & commit / diff inspection -> local Git workspace
3. Troubleshooting runbooks & postmortem docs -> Milvus + BM25 hybrid RAG
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
import inspect
from pathlib import Path
import re
from typing import Any, Callable

from guanwei.security.redaction import redact, redact_data


class DataSource(StrEnum):
    """Authoritative retrieval backends in the 5-layer architecture."""

    POSTGRESQL = "postgresql"
    GIT = "git"
    MILVUS_HYBRID = "milvus_hybrid"


class SourceIngestionRejectedError(ValueError):
    """Raised when a live source-code or unsupported file is sent to vector ingestion."""


# Pure source code files change on every commit and must be read from local Git
# rather than embedded into Milvus, preventing stale code chunks from misleading RAG.
FORBIDDEN_VECTOR_CODE_EXTENSIONS: frozenset[str] = frozenset({
    ".py", ".pyi",
    ".java", ".kt", ".scala",
    ".go",
    ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
    ".rs",
    ".c", ".cc", ".cpp", ".cxx", ".h", ".hpp",
    ".cs", ".rb", ".php", ".swift", ".sh", ".ps1", ".sql",
})

SUPPORTED_VECTOR_DOC_EXTENSIONS: frozenset[str] = frozenset({
    ".md", ".markdown", ".pdf", ".docx",
})

_SOURCE_ALIASES: dict[str, DataSource] = {
    "postgresql": DataSource.POSTGRESQL,
    "postgres": DataSource.POSTGRESQL,
    "pg": DataSource.POSTGRESQL,
    "realtime": DataSource.POSTGRESQL,
    "status": DataSource.POSTGRESQL,
    "git": DataSource.GIT,
    "code": DataSource.GIT,
    "workspace": DataSource.GIT,
    "milvus": DataSource.MILVUS_HYBRID,
    "milvus_hybrid": DataSource.MILVUS_HYBRID,
    "knowledge": DataSource.MILVUS_HYBRID,
    "runbook": DataSource.MILVUS_HYBRID,
    "rag": DataSource.MILVUS_HYBRID,
}

_CODE_FILE_REF = re.compile(
    r"(?<![A-Za-z0-9_])(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+"
    r"\.(?:py|java|go|ts|tsx|js|jsx|rs|c|cc|cpp|h|hpp)"
    r"(?:(?::|#L)\d+(?:-\d+)?)?(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_COMMIT_REF = re.compile(r"\b(?:commit|sha|rev)\s*[:=#]?\s*([0-9a-f]{7,40})\b", re.IGNORECASE)
_ENTITY_ID_REF = re.compile(
    r"\b(?:task_id|incident_id|ticket_id|action_id|job_id)\s*[:=]\s*([A-Za-z0-9_-]+)",
    re.IGNORECASE,
)

_REALTIME_PATTERNS: tuple[tuple[str, re.Pattern[str], float], ...] = (
    ("entity_id", _ENTITY_ID_REF, 3.0),
    ("live_status_zh", re.compile(
        r"实时状态|当前状态|运行状态|现在状态|当前健康|服务状态|在线状态|探针当前|当前探针"
    ), 2.5),
    ("active_incident_zh", re.compile(
        r"活跃故障|未恢复故障|当前故障单|待处理故障|未关闭工单|待审批工单|待确认草稿"
    ), 2.6),
    ("queue_runtime_zh", re.compile(
        r"排队任务|正在运行的任务|任务进度|执行进度|队列积压|队列状态|当前队列|告警发送状态|outbox\s*状态",
        re.IGNORECASE,
    ), 2.5),
    ("live_count_zh", re.compile(
        r"(?:当前|现在|目前|实时).{0,12}(?:多少|几个|列表|清单|健康|存活|挂了|恢复了吗)"
    ), 2.2),
    ("live_status_en", re.compile(
        r"\b(?:active\s+incidents?|running\s+tasks?|queued\s+tasks?|task\s+status|"
        r"incident\s+status|service\s+status|live\s+status|current\s+health|"
        r"worker\s+status|outbox\s+pending|pending\s+approvals?)\b",
        re.IGNORECASE,
    ), 2.5),
)

_GIT_PATTERNS: tuple[tuple[str, re.Pattern[str], float], ...] = (
    ("git_command", re.compile(
        r"\bgit\s+(?:diff|log|blame|show|status|bisect)\b", re.IGNORECASE
    ), 3.0),
    ("commit_ref", _COMMIT_REF, 2.8),
    ("code_file_ref", _CODE_FILE_REF, 2.4),
    ("latest_code_zh", re.compile(
        r"最新源码|最新代码|当前源码|本地源码|代码实现|函数实现|源码片段|看下源码|查看源码|代码第\s*\d+\s*行"
    ), 2.6),
    ("code_change_zh", re.compile(
        r"代码变更|提交变更|最近提交|近期提交|哪次提交|谁改了|谁修改了|最近改动|提交记录|PR\s*改动|变更比对",
        re.IGNORECASE,
    ), 2.6),
    ("git_en", re.compile(
        r"\b(?:recent\s+commits?|commit\s+history|code\s+changes?|pull\s+request\s+diff|"
        r"latest\s+source\s+code|source\s+file|git\s+workspace|blame\s+line)\b",
        re.IGNORECASE,
    ), 2.5),
)

_RUNBOOK_PATTERNS: tuple[tuple[str, re.Pattern[str], float], ...] = (
    ("howto_troubleshoot_zh", re.compile(
        r"怎么排查|如何排查|怎么处理|如何处理|怎么解决|如何解决|怎么定位|如何定位|排查步骤|排障步骤|修复方案"
    ), 2.4),
    ("manual_postmortem_zh", re.compile(
        r"排障手册|运维手册|故障手册|历史事故|事故复盘|历史复盘|应急预案|回滚\s*SOP|标准操作流程",
        re.IGNORECASE,
    ), 2.6),
    ("ops_symptoms", re.compile(
        r"\b(?:OOMKilled|CrashLoopBackOff|NXDOMAIN|EAI_AGAIN|502\s+Bad\s+Gateway|"
        r"503\s+Service\s+Unavailable|504\s+Gateway\s+Timeout|deadlock\s+detected|"
        r"maxmemory|Too\s+many\s+open\s+files)\b|"
        r"连接池耗尽|死锁|缓存击穿|缓存雪崩|内存打满|事件循环阻塞|探针失败|证书过期",
        re.IGNORECASE,
    ), 1.8),
    ("runbook_en", re.compile(
        r"\b(?:runbooks?|postmortems?|troubleshooting\s+guide|how\s+to\s+fix|"
        r"how\s+to\s+debug|incident\s+playbook|rollback\s+sop)\b",
        re.IGNORECASE,
    ), 2.4),
)


@dataclass(frozen=True)
class RouteDecision:
    """Deterministic routing outcome with matched evidence signals."""

    source: DataSource
    reason: str
    confidence: float
    matched_signals: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


def validate_vector_ingest_source(path: str | Path) -> Path:
    """Gate keeper before chunking/embedding documents into the vector index.

    Explicitly blocks source-code files (.py/.java/.go/.ts/.js/.rs/.c/.cpp, etc.)
    and `.git` artifacts so frequently mutated code never enters Milvus.
    """
    candidate = Path(path)
    parts_lower = {part.lower() for part in candidate.parts}
    if ".git" in parts_lower:
        raise SourceIngestionRejectedError(
            f"Git metadata path '{candidate}' cannot be ingested into vector storage."
        )
    if candidate.name.startswith("~$"):
        raise SourceIngestionRejectedError(
            f"Temporary office lock file '{candidate.name}' cannot be ingested."
        )
    suffix = candidate.suffix.lower()
    if suffix in FORBIDDEN_VECTOR_CODE_EXTENSIONS:
        raise SourceIngestionRejectedError(
            f"Source code file '{candidate.name}' ({suffix}) is blocked from vector "
            "ingestion to prevent stale code pollution; query live code via local Git."
        )
    if suffix not in SUPPORTED_VECTOR_DOC_EXTENSIONS:
        raise SourceIngestionRejectedError(
            f"Unsupported vector knowledge document format '{suffix or '<none>'}' "
            f"for '{candidate.name}'. Allowed: {sorted(SUPPORTED_VECTOR_DOC_EXTENSIONS)}."
        )
    return candidate


def _extract_query_metadata(query: str) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    if files := _CODE_FILE_REF.findall(query):
        meta["file_refs"] = list(dict.fromkeys(files))
    if commits := _COMMIT_REF.findall(query):
        meta["commit_refs"] = list(dict.fromkeys(commits))
    if entities := _ENTITY_ID_REF.findall(query):
        meta["entity_ids"] = list(dict.fromkeys(entities))
    return meta


def classify_query(
    query: str,
    *,
    explicit_source: str | DataSource | None = None,
    context: dict[str, Any] | None = None,
) -> RouteDecision:
    """Classify a diagnostic query into PostgreSQL, local Git, or Milvus+BM25 RAG."""
    if not isinstance(query, str) or not query.strip():
        raise ValueError("Query for source routing must be a non-empty string.")

    text = query.strip()
    meta = _extract_query_metadata(text)
    if context:
        if context.get("repo_path") and context.get("prefer_git"):
            meta["repo_path"] = str(context["repo_path"])
        if context.get("task_id"):
            meta.setdefault("entity_ids", []).append(str(context["task_id"]))
        if context.get("incident_id"):
            meta.setdefault("entity_ids", []).append(str(context["incident_id"]))

    override = explicit_source or (context.get("source") if isinstance(context, dict) else None)
    if override is not None:
        key = override.value if isinstance(override, DataSource) else str(override).strip().lower()
        if key not in _SOURCE_ALIASES:
            raise ValueError(f"Unknown data source override: {override!r}")
        chosen = _SOURCE_ALIASES[key]
        return RouteDecision(
            source=chosen,
            reason=f"Explicitly routed to {chosen.value} by caller policy.",
            confidence=1.0,
            matched_signals=("explicit_override",),
            metadata=meta,
        )

    scores: dict[DataSource, float] = {
        DataSource.POSTGRESQL: 0.0,
        DataSource.GIT: 0.0,
        DataSource.MILVUS_HYBRID: 0.0,
    }
    signals: dict[DataSource, list[str]] = {
        DataSource.POSTGRESQL: [],
        DataSource.GIT: [],
        DataSource.MILVUS_HYBRID: [],
    }

    for name, pattern, weight in _REALTIME_PATTERNS:
        if pattern.search(text):
            scores[DataSource.POSTGRESQL] += weight
            signals[DataSource.POSTGRESQL].append(name)

    for name, pattern, weight in _GIT_PATTERNS:
        if pattern.search(text):
            scores[DataSource.GIT] += weight
            signals[DataSource.GIT].append(name)

    for name, pattern, weight in _RUNBOOK_PATTERNS:
        if pattern.search(text):
            scores[DataSource.MILVUS_HYBRID] += weight
            signals[DataSource.MILVUS_HYBRID].append(name)

    # Guard against misrouting troubleshooting questions that merely mention
    # PostgreSQL/Git as technology names (e.g. "PostgreSQL 死锁怎么排查" -> Milvus RAG).
    if scores[DataSource.MILVUS_HYBRID] >= 2.4 and scores[DataSource.POSTGRESQL] == 0.0:
        if signals[DataSource.GIT] == ["code_file_ref"]:
            # If explicitly asking for a runbook while mentioning a file name, still prefer Git
            # only when code-inspection terms exist.
            scores[DataSource.MILVUS_HYBRID] += 0.5

    top_source = max(
        (DataSource.POSTGRESQL, DataSource.GIT, DataSource.MILVUS_HYBRID),
        key=lambda src: (
            scores[src],
            src == DataSource.MILVUS_HYBRID,
        ),
    )
    top_score = scores[top_source]

    if top_score == 0.0:
        return RouteDecision(
            source=DataSource.MILVUS_HYBRID,
            reason="Defaulted to Milvus + BM25 hybrid knowledge base for general troubleshooting query.",
            confidence=0.65,
            matched_signals=("default_knowledge_fallback",),
            metadata=meta,
        )

    total = sum(scores.values()) or top_score
    confidence = round(min(0.99, max(0.6, top_score / total)), 4)
    reasons = {
        DataSource.POSTGRESQL: (
            "Routed to PostgreSQL runtime store for live service/incident/task state."
        ),
        DataSource.GIT: (
            "Routed to local Git workspace for latest source code or commit diff inspection."
        ),
        DataSource.MILVUS_HYBRID: (
            "Routed to Milvus + BM25 hybrid RAG for ops runbooks and historical postmortems."
        ),
    }
    return RouteDecision(
        source=top_source,
        reason=reasons[top_source],
        confidence=confidence,
        matched_signals=tuple(signals[top_source]),
        metadata=meta,
    )


def _invoke_callback(callback: Callable[..., Any], query: str, decision: RouteDecision) -> Any:
    """Support both `fn(query)` and `fn(query, decision)` callback signatures."""
    try:
        sig = inspect.signature(callback)
        positional = [
            p for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
        if has_varargs or len(positional) >= 2:
            return callback(query, decision)
    except (TypeError, ValueError):
        pass
    return callback(query)


class SourceRouter:
    """Dispatches queries across PostgreSQL runtime state, local Git, and Milvus hybrid RAG."""

    def __init__(
        self,
        *,
        realtime_fn: Callable[..., Any] | None = None,
        git_fn: Callable[..., Any] | None = None,
        knowledge_fn: Callable[..., Any] | None = None,
        knowledge_root: Path | None = None,
        threshold: float | None = None,
    ) -> None:
        self._realtime_fn = realtime_fn
        self._git_fn = git_fn
        self._knowledge_fn = knowledge_fn
        self._knowledge_root = knowledge_root
        self._threshold = threshold

    def route(
        self,
        query: str,
        *,
        explicit_source: str | DataSource | None = None,
        context: dict[str, Any] | None = None,
    ) -> RouteDecision:
        return classify_query(query, explicit_source=explicit_source, context=context)

    def _default_knowledge_search(self, query: str) -> dict[str, Any]:
        from guanwei.retrieval.hybrid_search import search
        from guanwei.storage.knowledge_index import ROOT

        root = self._knowledge_root if self._knowledge_root is not None else ROOT
        return search(query, root=root, threshold=self._threshold)

    def _default_realtime_fallback(self, query: str, decision: RouteDecision) -> dict[str, Any]:
        return {
            "status": "unconfigured_callback",
            "source": DataSource.POSTGRESQL.value,
            "message": "PostgreSQL runtime status callback is not bound in this context.",
            "entity_ids": decision.metadata.get("entity_ids", []),
            "query": query,
        }

    def _default_git_fallback(self, query: str, decision: RouteDecision) -> dict[str, Any]:
        return {
            "status": "unconfigured_callback",
            "source": DataSource.GIT.value,
            "message": "Local Git workspace callback is not bound in this context.",
            "file_refs": decision.metadata.get("file_refs", []),
            "commit_refs": decision.metadata.get("commit_refs", []),
            "query": query,
        }

    def retrieve(
        self,
        query: str,
        *,
        explicit_source: str | DataSource | None = None,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        safe_query = redact(query)
        decision = self.route(safe_query, explicit_source=explicit_source, context=context)

        if decision.source == DataSource.POSTGRESQL:
            handler = self._realtime_fn or self._default_realtime_fallback
            raw = _invoke_callback(handler, safe_query, decision)
        elif decision.source == DataSource.GIT:
            handler = self._git_fn or self._default_git_fallback
            raw = _invoke_callback(handler, safe_query, decision)
        else:
            handler = self._knowledge_fn or self._default_knowledge_search
            raw = _invoke_callback(handler, safe_query, decision)

        return {
            "query": safe_query,
            "source": decision.source.value,
            "route": {
                "source": decision.source.value,
                "reason": decision.reason,
                "confidence": decision.confidence,
                "signals": list(decision.matched_signals),
                "metadata": redact_data(decision.metadata),
            },
            "data": redact_data(raw),
        }


def route_and_retrieve(
    query: str,
    *,
    realtime_fn: Callable[..., Any] | None = None,
    git_fn: Callable[..., Any] | None = None,
    knowledge_fn: Callable[..., Any] | None = None,
    knowledge_root: Path | None = None,
    threshold: float | None = None,
    explicit_source: str | DataSource | None = None,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One-shot three-way query classification and backend execution."""
    router = SourceRouter(
        realtime_fn=realtime_fn,
        git_fn=git_fn,
        knowledge_fn=knowledge_fn,
        knowledge_root=knowledge_root,
        threshold=threshold,
    )
    return router.retrieve(query, explicit_source=explicit_source, context=context)
