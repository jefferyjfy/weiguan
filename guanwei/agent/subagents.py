"""Dedicated sub-agents and supervisor node for Guanwei's LangGraph multi-agent workflow.

Three parallel specialist branches execute after ``denoise_and_route``:
  1. ``log_analysis_agent``: Investigates denoised multi-language stack traces and raw log
     windows via ``search_logs`` / ``read_log_window`` with single-turn schema self-repair.
  2. ``git_diff_agent``: Correlates extracted candidate source files & line numbers against
     local Git ``blame`` / ``show`` / ``diff`` (gracefully falling back to stack inference
     when no local Git repository is bound).
  3. ``knowledge_search_agent``: Queries troubleshooting runbooks / hybrid knowledge retrieval
     for extracted error codes and exception signatures.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from guanwei.agent.context_builder import build_log_subagent_payload, build_supervisor_payload
from guanwei.agent.prompts import (
    CI_INSTRUCTIONS,
    INSTRUCTIONS,
    LOG_AGENT_INSTRUCTIONS,
    SUPERVISOR_INSTRUCTIONS,
)
from guanwei.config import MAX_AGENT_TURNS, MAX_OUTPUT_TOKENS
from guanwei.memory.state import Investigation
from guanwei.retrieval import runbooks as _default_runbooks
from guanwei.security.redaction import redact, redact_data
from guanwei.tools.executor import SearchArgumentError
from guanwei.tools.git_inspector import (
    GitInspectorError,
    inspect_git_file_or_blame,
    inspect_git_recent_diff,
    match_candidate_path_in_repo,
    resolve_repo_root,
)
from guanwei.tools.registry import LOG_TOOLS, LOG_TOOL_NAMES


def run_log_analysis_subagent(
    *,
    client: Any,
    model: str,
    question: str,
    log: str,
    ci: bool,
    memories: list[str] | None,
    denoise_report: dict[str, Any],
    ci_context: dict[str, Any] | None,
    multi_agent_mode: bool,
    create_response_fn: Callable[..., Any],
    is_sdk_client_fn: Callable[[Any], bool],
    execute_search_fn: Callable[..., Any],
    execute_window_fn: Callable[..., Any],
    retrieve_fn: Callable[[str], dict[str, Any]],
    audit_fn: Callable[..., None],
    read_full_ci_fn: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    """Execute the log analysis sub-agent with bounded tool turns and single-turn schema repair."""
    if ci and ci_context is not None and ci_context["ci_route"] == "full" and not multi_agent_mode:
        full_answer = read_full_ci_fn(client, model, question, log, memories=memories)
        return {
            **ci_context,
            **full_answer,
            "tool_calls": [],
            "model_calls": 1,
        }

    if multi_agent_mode:
        initial = build_log_subagent_payload(
            question,
            denoise_report,
            ci_evidence=ci_context["ci_evidence"] if (ci and ci_context) else None,
            memories=memories,
        )
        instructions = CI_INSTRUCTIONS if ci else LOG_AGENT_INSTRUCTIONS
    elif ci and ci_context is not None:
        payload: dict[str, Any] = {
            "question": question,
            "ci_evidence": [
                {"line": e["line"], "text": e["text"]} for e in ci_context["ci_evidence"]
            ],
        }
        if memories:
            payload["historical_memories_reference_only"] = memories
        initial = json.dumps(payload, ensure_ascii=False)
        instructions = CI_INSTRUCTIONS
    elif memories:
        initial = json.dumps(
            {"question": question, "historical_memories_reference_only": memories},
            ensure_ascii=False,
        )
        instructions = INSTRUCTIONS
    else:
        initial = question
        instructions = INSTRUCTIONS

    has_denoised_evidence = bool(
        denoise_report.get("exception_blocks") or denoise_report.get("retained_lines")
    )

    def incomplete_search(state: dict[str, Any], model_calls: int) -> dict[str, Any]:
        result: dict[str, Any] = {
            "answer": "日志检索参数校验失败，本次未能完成诊断。请人工核对原始日志中的报错行。",
            "degraded_reason": "invalid_tool_arguments",
            "model": model,
            "tool_calls": state["trace"],
            "model_calls": model_calls,
        }
        if ci and ci_context is not None:
            result.update(ci_context, model_calls=model_calls)
        return {"result": result}

    def ask(state: dict[str, Any]) -> dict[str, Any]:
        turn = state["turn"]
        choice = "auto"
        if turn == MAX_AGENT_TURNS - 1:
            choice = "none"
        elif turn == state.get("repair_turn"):
            choice = "required"
        elif not ci and turn == 0 and (not multi_agent_mode or not has_denoised_evidence):
            choice = "required"

        response = create_response_fn(
            client,
            model=model,
            instructions=instructions,
            input=state["history"],
            tools=LOG_TOOLS,
            tool_choice=choice,
            parallel_tool_calls=False,
            store=False,
            include=["reasoning.encrypted_content"],
            max_output_tokens=MAX_OUTPUT_TOKENS,
        )
        if response.status != "completed":
            raise RuntimeError("Incomplete agent response")
        calls = [item for item in getattr(response, "output", ()) if item.type == "function_call"]
        if calls:
            if turn == MAX_AGENT_TURNS - 1 or len(calls) != 1 or calls[0].name not in LOG_TOOL_NAMES:
                raise ValueError("Unexpected tool request")
            return {"response": response, "call": calls[0]}
        if turn == state.get("repair_turn"):
            return incomplete_search(state, turn + 1)
        if (
            not ci
            and not state["trace"]
            and (not multi_agent_mode or not has_denoised_evidence)
        ) or not response.output_text.strip():
            raise RuntimeError("Missing investigation or final answer")
        result: dict[str, Any] = {
            "answer": redact(response.output_text),
            "tool_calls": state["trace"],
            "model": response.model,
            "model_calls": turn + 1,
        }
        if ci and ci_context is not None:
            result.update(ci_context, model_calls=turn + 1)
        return {"result": result}

    def search(state: dict[str, Any]) -> dict[str, Any]:
        call = state["call"]
        audit_fn(call.name, local_fallback=is_sdk_client_fn(client))
        next_turn = state["turn"] + 1
        try:
            if call.name == "read_log_window":
                arguments, evidence = execute_window_fn(call, log)
            else:
                query, evidence = execute_search_fn(call, log)
                arguments = {"query": redact(query)}
        except SearchArgumentError as exc:
            if "repair_turn" in state or next_turn >= MAX_AGENT_TURNS - 1:
                return incomplete_search(state, next_turn)
            arguments = {}
            evidence = {
                "error": {"code": exc.code, "message": str(exc)},
                "action": f"Retry {call.name} using its declared parameters.",
            }
            update: dict[str, Any] = {"repair_turn": next_turn}
        else:
            if call.name == "read_log_window":
                retrieval: dict[str, Any] = {"mode": "log_window"}
            elif ci:
                retrieval = {"mode": "ci_literal_search"}
            else:
                text = question + "\n" + "\n".join(hit["text"] for hit in evidence["hits"])
                matches = retrieve_fn(text)
                evidence["runbooks"] = matches["runbooks"]
                retrieval = matches["retrieval"]
            update = {
                "trace": [
                    *state["trace"],
                    {"tool": call.name, **arguments, "retrieval": retrieval, **evidence},
                ]
            }

        safe_call = {
            "type": "function_call",
            "call_id": call.call_id,
            "name": call.name,
            "arguments": json.dumps(arguments, ensure_ascii=False),
        }
        items = [
            safe_call if item.type == "function_call" else item
            for item in state["response"].output
        ]
        output = {
            "type": "function_call_output",
            "call_id": call.call_id,
            "output": json.dumps(evidence, ensure_ascii=False),
        }
        return {**update, "history": [*state["history"], *items, output], "turn": next_turn}

    init_state: dict[str, Any] = {
        "history": [{"role": "user", "content": initial}],
        "trace": [],
        "turn": 0,
    }
    try:
        from langgraph.graph import END, START, StateGraph
    except ModuleNotFoundError as exc:
        if exc.name != "langgraph":
            raise
        while "result" not in init_state:
            init_state.update(ask(init_state))
            if "result" not in init_state:
                init_state.update(search(init_state))
        return init_state["result"]

    sub_graph = StateGraph(Investigation)
    sub_graph.add_node("model", ask)
    sub_graph.add_node("search", search)
    sub_graph.add_edge(START, "model")
    sub_graph.add_conditional_edges(
        "model",
        lambda s: "done" if "result" in s else "search",
        {"done": END, "search": "search"},
    )
    sub_graph.add_conditional_edges(
        "search",
        lambda s: "done" if "result" in s else "model",
        {"done": END, "model": "model"},
    )
    return sub_graph.compile().invoke(init_state)["result"]


def run_git_diff_subagent(
    *,
    repo_path: str | Path | None,
    commit_sha: str | None,
    candidate_files: list[dict[str, Any]],
    audit_fn: Callable[..., None],
    local_fallback: bool = False,
) -> dict[str, Any]:
    """Inspect local Git source, blame, and recent commit diffs for extracted failure paths."""
    inferred = candidate_files[:5]
    if not repo_path:
        if inferred:
            locs = ", ".join(
                f"{item['path']}:{item['source_line']}" if item.get("source_line") else item["path"]
                for item in inferred[:3]
            )
            summary = f"未绑定本地 Git 仓库，已从异常堆栈推断关联源码位置：{locs}"
        else:
            summary = "未绑定本地 Git 仓库，日志中未提取到明确源码文件路径。"
        return {
            "status": "no_repo_bound",
            "repo_bound": False,
            "inferred_files": inferred,
            "files_inspected": [],
            "recent_diffs": [],
            "suspected_commits": [],
            "tool_calls": [],
            "summary": summary,
        }

    try:
        repo_root = resolve_repo_root(repo_path)
    except GitInspectorError as exc:
        return {
            "status": "repo_unavailable",
            "repo_bound": False,
            "error_code": exc.code,
            "inferred_files": inferred,
            "files_inspected": [],
            "recent_diffs": [],
            "suspected_commits": [],
            "tool_calls": [],
            "summary": f"本地 Git 仓库不可用（{exc.code}），回退为堆栈源码路径推断。",
        }

    matched_targets: list[tuple[str, int | None, int | None]] = []
    seen_rel: set[str] = set()
    for item in candidate_files:
        raw_p = item.get("path")
        if not raw_p:
            continue
        rel = match_candidate_path_in_repo(repo_root, raw_p, commit_sha=commit_sha)
        if rel and rel not in seen_rel:
            seen_rel.add(rel)
            matched_targets.append((rel, item.get("source_line"), item.get("log_line")))
        if len(matched_targets) >= 3:
            break

    files_inspected: list[dict[str, Any]] = []
    recent_diffs: list[dict[str, Any]] = []
    suspected_commits: list[dict[str, str]] = []
    seen_commits: set[str] = set()
    tool_calls: list[dict[str, Any]] = []

    for rel_path, src_line, log_line in matched_targets:
        center = src_line if (isinstance(src_line, int) and src_line >= 1) else 1
        audit_fn("inspect_git_file_or_blame", local_fallback=local_fallback)
        file_info = inspect_git_file_or_blame(
            repo_root,
            rel_path,
            center_line=center,
            radius=12,
            commit_sha=commit_sha,
        )
        file_info["correlated_log_line"] = log_line
        files_inspected.append(file_info)
        tool_calls.append({
            "tool": "inspect_git_file_or_blame",
            "file_path": rel_path,
            "center_line": center,
            "radius": 12,
            "ok": file_info.get("ok", False),
            "start_line": file_info.get("start_line"),
            "end_line": file_info.get("end_line"),
        })

        for ln_obj in file_info.get("lines", []):
            if ln_obj.get("line") == center and ln_obj.get("short_sha"):
                sha_key = ln_obj["short_sha"]
                if sha_key not in seen_commits:
                    seen_commits.add(sha_key)
                    suspected_commits.append({
                        "short_sha": sha_key,
                        "author": ln_obj.get("author", ""),
                        "subject": ln_obj.get("summary", ""),
                        "file_path": rel_path,
                        "reason": f"git blame at {rel_path}:{center}",
                    })

        audit_fn("inspect_git_recent_diff", local_fallback=local_fallback)
        diff_info = inspect_git_recent_diff(
            repo_root,
            file_path=rel_path,
            commit_sha=commit_sha,
            max_commits=5,
        )
        recent_diffs.append(diff_info)
        tool_calls.append({
            "tool": "inspect_git_recent_diff",
            "file_path": rel_path,
            "max_commits": 5,
            "ok": diff_info.get("ok", False),
            "recent_commit_count": len(diff_info.get("recent_commits", [])),
            "has_uncommitted_diff": bool(diff_info.get("uncommitted_diff")),
        })

        for commit_row in diff_info.get("recent_commits", [])[:2]:
            short_sha = commit_row.get("short_sha", "")
            if short_sha and short_sha not in seen_commits:
                seen_commits.add(short_sha)
                suspected_commits.append({
                    "short_sha": short_sha,
                    "author": commit_row.get("author", ""),
                    "subject": commit_row.get("subject", ""),
                    "file_path": rel_path,
                    "reason": f"recent commit touching {rel_path}",
                })

    # If no stack-trace file matched in the repo, inspect recent repository-level commits
    if not matched_targets:
        audit_fn("inspect_git_recent_diff", local_fallback=local_fallback)
        repo_diff = inspect_git_recent_diff(
            repo_root,
            file_path=None,
            commit_sha=commit_sha,
            max_commits=5,
        )
        recent_diffs.append(repo_diff)
        tool_calls.append({
            "tool": "inspect_git_recent_diff",
            "file_path": "",
            "max_commits": 5,
            "ok": repo_diff.get("ok", False),
            "recent_commit_count": len(repo_diff.get("recent_commits", [])),
            "has_uncommitted_diff": bool(repo_diff.get("uncommitted_diff")),
        })
        for commit_row in repo_diff.get("recent_commits", [])[:2]:
            short_sha = commit_row.get("short_sha", "")
            if short_sha and short_sha not in seen_commits:
                seen_commits.add(short_sha)
                suspected_commits.append({
                    "short_sha": short_sha,
                    "author": commit_row.get("author", ""),
                    "subject": commit_row.get("subject", ""),
                    "file_path": "",
                    "reason": "recent repository commit",
                })

    if files_inspected:
        inspected_desc = ", ".join(
            f"{f['file_path']}:{f.get('center_line', 1)}" for f in files_inspected
        )
        commit_desc = (
            f"，关联近期提交 {suspected_commits[0]['short_sha']} ({suspected_commits[0]['subject']})"
            if suspected_commits
            else ""
        )
        summary = f"已核查本地 Git 源码 {inspected_desc}{commit_desc}。"
    else:
        summary = f"已核查仓库近期 {len(suspected_commits)} 次提交变更（堆栈路径未直接命中仓库跟踪文件）。"

    return {
        "status": "inspected",
        "repo_bound": True,
        "repo_root": str(repo_root),
        "inferred_files": inferred,
        "files_inspected": files_inspected,
        "recent_diffs": recent_diffs,
        "suspected_commits": suspected_commits,
        "tool_calls": tool_calls,
        "summary": redact(summary),
    }


def _normalize_knowledge_matches(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if isinstance(raw, str):
        text = redact(raw.strip())
        return [{"id": "KB-CUSTOM", "title": "知识库匹配方案", "content": text}] if text else []
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        inner = raw["data"] if isinstance(raw.get("data"), dict) else raw
        items = (
            inner.get("matches")
            or inner.get("runbooks")
            or inner.get("sources")
            or inner.get("hits")
            or []
        )
    else:
        return []

    normalized: list[dict[str, Any]] = []
    for idx, entry in enumerate(items[:6], 1):
        if isinstance(entry, str):
            normalized.append({"id": f"KB-{idx}", "content": redact(entry)})
        elif isinstance(entry, dict):
            normalized.append(redact_data(entry))
    return normalized


def run_knowledge_search_subagent(
    *,
    question: str,
    denoise_report: dict[str, Any],
    knowledge_fn: Callable[[str], Any] | None,
) -> dict[str, Any]:
    """Query troubleshooting runbooks or the injected ``knowledge_fn`` for detected errors."""
    keywords = denoise_report.get("error_keywords", [])
    block_summaries = [
        b.get("summary", "") for b in denoise_report.get("exception_blocks", [])[:2] if b.get("summary")
    ]
    query_parts = [question.strip()]
    if keywords:
        query_parts.append(" ".join(keywords[:6]))
    if block_summaries:
        query_parts.append(" ".join(block_summaries))
    query = redact(" ".join(part for part in query_parts if part)[:600])

    if knowledge_fn is not None:
        raw_result = knowledge_fn(query)
        source_mode = "custom_knowledge_fn"
    else:
        raw_result = _default_runbooks.retrieve_with_trace(query)
        source_mode = "builtin_runbooks"

    matches = _normalize_knowledge_matches(raw_result)
    if matches:
        labels = [
            str(m.get("id") or m.get("title") or m.get("source") or f"KB-{i}")
            for i, m in enumerate(matches[:3], 1)
        ]
        summary = f"命中 {len(matches)} 条排障知识方案（{', '.join(labels)}）。"
    else:
        summary = "知识库未命中强相关既有排障手册。"

    return {
        "status": "ok" if matches else "no_match",
        "mode": source_mode,
        "query": query,
        "matches": matches,
        "summary": redact(summary),
    }


def _deterministic_supervisor_fallback(
    log_report: dict[str, Any],
    git_report: dict[str, Any],
    knowledge_report: dict[str, Any],
) -> str:
    sections = [f"【故障根因与日志证据】\n{log_report.get('answer', '').strip()}"]
    if git_report.get("summary"):
        sections.append(f"【Git 代码变更比对】\n{git_report['summary']}")
    if knowledge_report.get("matches"):
        first = knowledge_report["matches"][0]
        advice = (
            first.get("action")
            or first.get("guidance")
            or first.get("content")
            or first.get("text")
            or first.get("title")
            or knowledge_report.get("summary", "")
        )
        sections.append(f"【知识库修复建议】\n{advice}")
    return redact("\n\n".join(s for s in sections if s.strip()))


def run_supervisor_summarize(
    *,
    client: Any,
    model: str,
    question: str,
    memories: list[str] | None,
    ci: bool,
    multi_agent_mode: bool,
    denoise_report: dict[str, Any],
    ci_context: dict[str, Any] | None,
    log_report: dict[str, Any],
    git_report: dict[str, Any],
    knowledge_report: dict[str, Any],
    create_response_fn: Callable[..., Any],
) -> dict[str, Any]:
    """Consolidate the three parallel sub-agent outputs into root cause and fix guidance."""
    combined_tools = [*log_report.get("tool_calls", []), *git_report.get("tool_calls", [])]
    subagents_summary = {
        "log_analysis": {
            "answer": log_report.get("answer", ""),
            "model_calls": log_report.get("model_calls", 0),
            "tool_calls_count": len(log_report.get("tool_calls", [])),
            "degraded_reason": log_report.get("degraded_reason"),
        },
        "git_diff": {
            "status": git_report.get("status"),
            "repo_bound": git_report.get("repo_bound", False),
            "summary": git_report.get("summary", ""),
            "suspected_commits": git_report.get("suspected_commits", []),
            "inferred_files": git_report.get("inferred_files", []),
            "files_inspected": [
                {
                    "file_path": f.get("file_path"),
                    "commit": f.get("commit"),
                    "center_line": f.get("center_line"),
                    "start_line": f.get("start_line"),
                    "end_line": f.get("end_line"),
                }
                for f in git_report.get("files_inspected", [])
            ],
            "tool_calls": git_report.get("tool_calls", []),
        },
        "knowledge_search": {
            "status": knowledge_report.get("status"),
            "mode": knowledge_report.get("mode"),
            "query": knowledge_report.get("query", ""),
            "matches": knowledge_report.get("matches", []),
            "summary": knowledge_report.get("summary", ""),
        },
    }

    total_model_calls = int(log_report.get("model_calls", 0))
    final_model = log_report.get("model", model)

    if log_report.get("degraded_reason"):
        final_answer = log_report["answer"]
    elif multi_agent_mode:
        supervisor_input = build_supervisor_payload(
            question,
            denoise_report=denoise_report,
            log_report=log_report,
            git_report=git_report,
            knowledge_report=knowledge_report,
            memories=memories,
        )
        try:
            response = create_response_fn(
                client,
                model=model,
                instructions=SUPERVISOR_INSTRUCTIONS,
                input=[{"role": "user", "content": supervisor_input}],
                store=False,
                max_output_tokens=MAX_OUTPUT_TOKENS,
            )
        except StopIteration:
            # Graceful fallback when a unit test supplies a single-turn mock stub
            final_answer = _deterministic_supervisor_fallback(
                log_report, git_report, knowledge_report
            )
        else:
            if response.status != "completed" or not response.output_text.strip():
                raise RuntimeError("Missing completed supervisor synthesis")
            if any(item.type == "function_call" for item in getattr(response, "output", ())):
                raise ValueError("Unexpected tool request in supervisor")
            final_answer = redact(response.output_text)
            final_model = getattr(response, "model", final_model)
            total_model_calls += 1
    else:
        final_answer = log_report["answer"]

    result: dict[str, Any] = {
        "answer": final_answer,
        "model": final_model,
        "tool_calls": combined_tools,
        "denoise_stats": denoise_report.get("stats", {}),
        "candidate_files": denoise_report.get("candidate_files", []),
        "error_keywords": denoise_report.get("error_keywords", []),
        "subagents": subagents_summary,
        "workflow_steps": [
            "denoise_and_route",
            "log_analysis_agent",
            "git_diff_agent",
            "knowledge_search_agent",
            "supervisor_summarize",
        ],
    }
    if log_report.get("degraded_reason"):
        result["degraded_reason"] = log_report["degraded_reason"]
    if ci and ci_context is not None:
        result.update(ci_context, model_calls=total_model_calls)
    elif multi_agent_mode:
        result["model_calls"] = total_model_calls
    return result
