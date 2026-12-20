"""Per-investigation memory and LangGraph multi-agent state schemas."""
from __future__ import annotations

import operator
from typing import Annotated, Any, TypedDict


class Investigation(TypedDict, total=False):
    history: list
    trace: list
    turn: int
    repair_turn: int
    response: object
    call: object
    result: dict


class MultiAgentState(TypedDict, total=False):
    question: str
    log: str
    ci: bool
    memories: list[str] | None
    repo_path: str | None
    commit_sha: str | None
    multi_agent: bool
    denoise_report: dict[str, Any]
    ci_context: dict[str, Any] | None
    candidate_files: list[dict[str, Any]]
    error_keywords: list[str]
    log_report: dict[str, Any]
    git_report: dict[str, Any]
    knowledge_report: dict[str, Any]
    completed_nodes: Annotated[list[str], operator.add]
    result: dict[str, Any]
