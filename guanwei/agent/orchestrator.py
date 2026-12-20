from __future__ import annotations

import json
from pathlib import Path
import threading
from typing import Any, Callable

from guanwei.agent.prompts import CI_FULL_INSTRUCTIONS, CI_INSTRUCTIONS, INSTRUCTIONS
from guanwei.agent.subagents import (
    run_git_diff_subagent,
    run_knowledge_search_subagent,
    run_log_analysis_subagent,
    run_supervisor_summarize,
)
from guanwei.config import MAX_AGENT_TURNS, MAX_OUTPUT_TOKENS
from guanwei.memory.state import Investigation, MultiAgentState
from guanwei.models.client import create_response, is_sdk_client
from guanwei.retrieval.ci_context import number_lines, prepare_ci_context
from guanwei.retrieval.log_denoiser import denoise_log
from guanwei.retrieval.runbooks import retrieve_with_trace
from guanwei.security.limits import audit_tool
from guanwei.security.redaction import redact, redact_data
from guanwei.tools.executor import SearchArgumentError, execute_search, execute_window
from guanwei.tools.registry import LOG_TOOLS, LOG_TOOL_NAMES


def read_full_ci(client, model, question, log, *, memories=None):
    payload = {"question": redact(question), "log": number_lines(redact(log))}
    if memories:
        payload["historical_memories_reference_only"] = [redact(str(m)) for m in memories]
    content = json.dumps(payload, ensure_ascii=False)
    response = create_response(
        client,
        model=model,
        instructions=CI_FULL_INSTRUCTIONS,
        input=[{"role": "user", "content": content}],
        store=False,
        max_output_tokens=MAX_OUTPUT_TOKENS,
    )
    if response.status != "completed" or not response.output_text.strip():
        raise RuntimeError("Missing completed CI answer")
    if any(item.type == "function_call" for item in getattr(response, "output", ())):
        raise ValueError("Unexpected tool request")
    return {"answer": redact(response.output_text), "model": response.model}


def _extract_checkpoint_slice(raw_entry: dict[str, Any]) -> dict[str, Any]:
    if isinstance(raw_entry, dict) and isinstance(raw_entry.get("checkpoint_data"), dict):
        return raw_entry["checkpoint_data"]
    return raw_entry if isinstance(raw_entry, dict) else {}


def build_multi_agent_graph(
    *,
    client: Any,
    model: str,
    knowledge_fn: Callable[[str], Any] | None = None,
    on_step: Callable[[str, dict[str, Any]], None] | None = None,
    completed_steps: dict[str, dict[str, Any]] | None = None,
):
    """Build and compile the 5-node LangGraph StateGraph with 3-way parallel Send fan-out."""
    from langgraph.graph import END, START, StateGraph
    from langgraph.types import Send

    step_lock = threading.Lock()
    saved = {
        k: _extract_checkpoint_slice(v)
        for k, v in (completed_steps or {}).items()
        if isinstance(v, dict)
    }

    def emit_step(step_name: str, summary: dict[str, Any]) -> None:
        if on_step is not None:
            safe_payload = redact_data({"step": step_name, **summary})
            with step_lock:
                on_step(step_name, safe_payload)

    def denoise_and_route(state: MultiAgentState) -> dict[str, Any]:
        if "denoise_and_route" in saved and "denoise_report" in saved["denoise_and_route"]:
            cached = saved["denoise_and_route"]
            return {
                "denoise_report": cached["denoise_report"],
                "ci_context": cached.get("ci_context"),
                "candidate_files": cached.get("candidate_files", []),
                "error_keywords": cached.get("error_keywords", []),
                "completed_nodes": ["denoise_and_route"],
            }

        report = denoise_log(state["log"])
        ci_ctx = prepare_ci_context(state["log"]) if state.get("ci") else None
        update = {
            "denoise_report": report,
            "ci_context": ci_ctx,
            "candidate_files": report["candidate_files"],
            "error_keywords": report["error_keywords"],
            "completed_nodes": ["denoise_and_route"],
        }
        emit_step(
            "denoise_and_route",
            {
                "status": "completed",
                "stats": report["stats"],
                "candidate_files": report["candidate_files"][:5],
                "error_keywords": report["error_keywords"][:8],
                "ci_route": ci_ctx["ci_route"] if ci_ctx else None,
                "checkpoint_data": {
                    "denoise_report": report,
                    "ci_context": ci_ctx,
                    "candidate_files": report["candidate_files"],
                    "error_keywords": report["error_keywords"],
                },
            },
        )
        return update

    def dispatch_parallel_subagents(state: MultiAgentState):
        return [
            Send("log_analysis_agent", state),
            Send("git_diff_agent", state),
            Send("knowledge_search_agent", state),
        ]

    def log_analysis_agent(state: MultiAgentState) -> dict[str, Any]:
        if "log_analysis_agent" in saved and "log_report" in saved["log_analysis_agent"]:
            return {
                "log_report": saved["log_analysis_agent"]["log_report"],
                "completed_nodes": ["log_analysis_agent"],
            }

        report = run_log_analysis_subagent(
            client=client,
            model=model,
            question=state["question"],
            log=state["log"],
            ci=bool(state.get("ci")),
            memories=state.get("memories"),
            denoise_report=state["denoise_report"],
            ci_context=state.get("ci_context"),
            multi_agent_mode=bool(state.get("multi_agent")),
            create_response_fn=create_response,
            is_sdk_client_fn=is_sdk_client,
            execute_search_fn=execute_search,
            execute_window_fn=execute_window,
            retrieve_fn=retrieve_with_trace,
            audit_fn=audit_tool,
            read_full_ci_fn=read_full_ci,
        )
        emit_step(
            "log_analysis_agent",
            {
                "status": "degraded" if report.get("degraded_reason") else "completed",
                "tool_calls_count": len(report.get("tool_calls", [])),
                "model_calls": report.get("model_calls", 0),
                "summary": report.get("answer", "")[:300],
                "checkpoint_data": {"log_report": report},
            },
        )
        return {"log_report": report, "completed_nodes": ["log_analysis_agent"]}

    def git_diff_agent(state: MultiAgentState) -> dict[str, Any]:
        if "git_diff_agent" in saved and "git_report" in saved["git_diff_agent"]:
            return {
                "git_report": saved["git_diff_agent"]["git_report"],
                "completed_nodes": ["git_diff_agent"],
            }

        report = run_git_diff_subagent(
            repo_path=state.get("repo_path"),
            commit_sha=state.get("commit_sha"),
            candidate_files=state.get("candidate_files", []),
            audit_fn=audit_tool,
            local_fallback=is_sdk_client(client),
        )
        emit_step(
            "git_diff_agent",
            {
                "status": report["status"],
                "repo_bound": report["repo_bound"],
                "files_inspected_count": len(report.get("files_inspected", [])),
                "suspected_commits": report.get("suspected_commits", [])[:3],
                "summary": report.get("summary", ""),
                "checkpoint_data": {"git_report": report},
            },
        )
        return {"git_report": report, "completed_nodes": ["git_diff_agent"]}

    def knowledge_search_agent(state: MultiAgentState) -> dict[str, Any]:
        if "knowledge_search_agent" in saved and "knowledge_report" in saved["knowledge_search_agent"]:
            return {
                "knowledge_report": saved["knowledge_search_agent"]["knowledge_report"],
                "completed_nodes": ["knowledge_search_agent"],
            }

        report = run_knowledge_search_subagent(
            question=state["question"],
            denoise_report=state["denoise_report"],
            knowledge_fn=knowledge_fn,
        )
        emit_step(
            "knowledge_search_agent",
            {
                "status": report["status"],
                "matches_count": len(report.get("matches", [])),
                "query": report.get("query", ""),
                "summary": report.get("summary", ""),
                "checkpoint_data": {"knowledge_report": report},
            },
        )
        return {"knowledge_report": report, "completed_nodes": ["knowledge_search_agent"]}

    def supervisor_summarize(state: MultiAgentState) -> dict[str, Any]:
        if "supervisor_summarize" in saved and "result" in saved["supervisor_summarize"]:
            return {
                "result": saved["supervisor_summarize"]["result"],
                "completed_nodes": ["supervisor_summarize"],
            }

        result = run_supervisor_summarize(
            client=client,
            model=model,
            question=state["question"],
            memories=state.get("memories"),
            ci=bool(state.get("ci")),
            multi_agent_mode=bool(state.get("multi_agent")),
            denoise_report=state["denoise_report"],
            ci_context=state.get("ci_context"),
            log_report=state["log_report"],
            git_report=state["git_report"],
            knowledge_report=state["knowledge_report"],
            create_response_fn=create_response,
        )
        emit_step(
            "supervisor_summarize",
            {
                "status": "degraded" if result.get("degraded_reason") else "completed",
                "tool_calls_count": len(result.get("tool_calls", [])),
                "summary": result.get("answer", "")[:300],
                "checkpoint_data": {"result": result},
            },
        )
        return {"result": result, "completed_nodes": ["supervisor_summarize"]}

    graph = StateGraph(MultiAgentState)
    graph.add_node("denoise_and_route", denoise_and_route)
    graph.add_node("log_analysis_agent", log_analysis_agent)
    graph.add_node("git_diff_agent", git_diff_agent)
    graph.add_node("knowledge_search_agent", knowledge_search_agent)
    graph.add_node("supervisor_summarize", supervisor_summarize)

    graph.add_edge(START, "denoise_and_route")
    graph.add_conditional_edges(
        "denoise_and_route",
        dispatch_parallel_subagents,
        ["log_analysis_agent", "git_diff_agent", "knowledge_search_agent"],
    )
    graph.add_edge(
        ["log_analysis_agent", "git_diff_agent", "knowledge_search_agent"],
        "supervisor_summarize",
    )
    graph.add_edge("supervisor_summarize", END)
    return graph.compile()


def run_agent(
    client,
    model,
    question,
    log,
    *,
    ci: bool = False,
    memories: list[str] | None = None,
    repo_path: str | Path | None = None,
    commit_sha: str | None = None,
    knowledge_fn: Callable[[str], Any] | None = None,
    on_step: Callable[[str, dict[str, Any]], None] | None = None,
    multi_agent: bool | None = None,
    completed_steps: dict[str, dict[str, Any]] | None = None,
    resume_checkpoints: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run the LangGraph 3-way parallel multi-agent troubleshooting workflow.

    Maintains 100% backward compatibility with single-log / CI invocations while
    activating multi-source LLM supervisor synthesis whenever ``repo_path``,
    ``knowledge_fn``, or ``multi_agent=True`` is supplied.
    """
    safe_question, safe_log = redact(question), redact(log)
    safe_memories = [redact(str(m)) for m in memories] if memories else None
    use_multi_agent_synthesis = (
        bool(multi_agent)
        if multi_agent is not None
        else (repo_path is not None or knowledge_fn is not None)
    )
    merged_checkpoints = {**(resume_checkpoints or {}), **(completed_steps or {})}

    initial_state: MultiAgentState = {
        "question": safe_question,
        "log": safe_log,
        "ci": bool(ci),
        "memories": safe_memories,
        "repo_path": str(repo_path) if repo_path is not None else None,
        "commit_sha": commit_sha,
        "multi_agent": use_multi_agent_synthesis,
        "completed_nodes": [],
    }

    compiled = build_multi_agent_graph(
        client=client,
        model=model,
        knowledge_fn=knowledge_fn,
        on_step=on_step,
        completed_steps=merged_checkpoints or None,
    )
    final_state = compiled.invoke(initial_state)
    result = final_state["result"]
    if merged_checkpoints and "resumed_from_steps" not in result:
        result = {**result, "resumed_from_steps": list(merged_checkpoints.keys())}
    return result


def run_multi_agent(
    client,
    model,
    question,
    log,
    *,
    repo_path: str | Path | None = None,
    commit_sha: str | None = None,
    knowledge_fn: Callable[[str], Any] | None = None,
    on_step: Callable[[str, dict[str, Any]], None] | None = None,
    ci: bool = False,
    memories: list[str] | None = None,
    completed_steps: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Explicit entry point always enabling 3-branch supervisor LLM synthesis."""
    return run_agent(
        client,
        model,
        question,
        log,
        ci=ci,
        memories=memories,
        repo_path=repo_path,
        commit_sha=commit_sha,
        knowledge_fn=knowledge_fn,
        on_step=on_step,
        multi_agent=True,
        completed_steps=completed_steps,
    )
