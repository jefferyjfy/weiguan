import json
from typing import Any

from guanwei.config import MAX_CONTEXT_CHARS
from guanwei.agent.prompts import SYSTEM_PROMPT
from guanwei.security.redaction import redact_data


def build_messages(
    question: str,
    log_text: str,
    history: list[dict[str, str]] | None = None,
    *, first_line: int = 1,
) -> list[dict[str, str]]:
    """Construct the entire context explicitly; history is not account chat history."""
    if not question.strip() or not log_text.strip():
        raise ValueError("问题和日志都不能为空。")
    previous = []
    for message in history or []:
        if message.get("role") not in {"user", "assistant"}:
            raise ValueError("历史记录只接受 user 或 assistant，不接受注入 system/tool。")
        if not isinstance(message.get("content"), str):
            raise ValueError("历史消息内容必须是文本。")
        previous.append({"role": message["role"], "content": message["content"]})
    lines = log_text.replace("\r\n", "\n").removesuffix("\n").split("\n")
    numbered = "\n".join(f"L{i}: {line}" for i, line in enumerate(lines, first_line))
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        *previous,
        {"role": "user", "content": f"问题：{question}\n\n待分析日志（行号仅指本次输入）：\n{numbered}"},
    ]
    if sum(len(message["content"]) for message in messages) > MAX_CONTEXT_CHARS:
        raise ValueError("上下文超过示例的 16000 字符上限；请明确选取片段，不会自动截断。")
    return messages


def build_log_subagent_payload(
    question: str,
    denoise_report: dict[str, Any],
    *,
    ci_evidence: list[dict[str, Any]] | None = None,
    memories: list[str] | None = None,
) -> str:
    """Assemble bounded JSON payload for the log analysis sub-agent."""
    payload: dict[str, Any] = {
        "question": question,
        "denoise_stats": denoise_report.get("stats", {}),
        "denoised_evidence": [
            {"line": item["line"], "text": item["text"]}
            for item in denoise_report.get("retained_lines", [])[:45]
        ],
        "candidate_files": denoise_report.get("candidate_files", [])[:8],
        "error_keywords": denoise_report.get("error_keywords", [])[:10],
    }
    if ci_evidence is not None:
        payload["ci_evidence"] = [
            {"line": e["line"], "text": e["text"]} for e in ci_evidence[:25]
        ]
    if memories:
        payload["historical_memories_reference_only"] = memories
    return json.dumps(redact_data(payload), ensure_ascii=False)


def build_supervisor_payload(
    question: str,
    *,
    denoise_report: dict[str, Any],
    log_report: dict[str, Any],
    git_report: dict[str, Any],
    knowledge_report: dict[str, Any],
    memories: list[str] | None = None,
) -> str:
    """Assemble bounded synthesis payload from the three parallel sub-agents."""
    git_compact = {
        "status": git_report.get("status"),
        "repo_bound": git_report.get("repo_bound", False),
        "summary": git_report.get("summary", ""),
        "inferred_files": git_report.get("inferred_files", [])[:5],
        "suspected_commits": git_report.get("suspected_commits", [])[:5],
        "files_inspected": [
            {
                "file_path": f.get("file_path"),
                "commit": f.get("commit"),
                "center_line": f.get("center_line"),
                "lines": f.get("lines", [])[:25],
            }
            for f in git_report.get("files_inspected", [])[:3]
        ],
        "recent_diffs": [
            {
                "file_path": d.get("file_path"),
                "recent_commits": d.get("recent_commits", [])[:4],
                "uncommitted_diff": (d.get("uncommitted_diff") or "")[:1200],
                "diff_excerpt": (d.get("diff_excerpt") or "")[:2000],
            }
            for d in git_report.get("recent_diffs", [])[:3]
        ],
    }
    payload: dict[str, Any] = {
        "question": question,
        "denoise_stats": denoise_report.get("stats", {}),
        "log_analysis": {
            "findings": log_report.get("answer", ""),
            "tool_calls_count": len(log_report.get("tool_calls", [])),
            "key_evidence_lines": [
                {"line": item["line"], "text": item["text"][:240]}
                for item in denoise_report.get("retained_lines", [])[:15]
            ],
        },
        "git_diff_analysis": git_compact,
        "knowledge_search": {
            "status": knowledge_report.get("status"),
            "query": knowledge_report.get("query", ""),
            "matches": knowledge_report.get("matches", [])[:5],
        },
    }
    if memories:
        payload["historical_memories_reference_only"] = memories
    text = json.dumps(redact_data(payload), ensure_ascii=False)
    if len(text) > MAX_CONTEXT_CHARS:
        # Trim diff_excerpt first while preserving log line citations and commit metadata
        for d in payload["git_diff_analysis"]["recent_diffs"]:
            d["diff_excerpt"] = d["diff_excerpt"][:500]
            d["uncommitted_diff"] = d["uncommitted_diff"][:300]
        text = json.dumps(redact_data(payload), ensure_ascii=False)
    return text
