import inspect
import json
import os
import sqlite3
from contextlib import closing
from typing import Any

from guanwei.config import DB, DEFAULT_MODEL, PROJECT_ROOT, get_database_url
from guanwei.models.client import create_client, call_model
from guanwei.agent.orchestrator import run_agent
from guanwei.agent.prompts import INSTRUCTIONS
from guanwei.tools.registry import LOG_TOOLS
from guanwei.retrieval.runbooks import retrieve_with_trace
from guanwei.retrieval.source_router import SourceRouter
from guanwei.storage.database import connect, is_postgres_url
from guanwei.storage import task_store
from guanwei.security.limits import model_context
from guanwei.memory import long_term


def _retry_busy(stop, operation, *args):
    while True:
        try:
            return operation(*args)
        except sqlite3.OperationalError as exc:
            # Extended SQLite result codes retain the primary code in the low byte.
            code = getattr(exc, "sqlite_errorcode", 0) & 0xff
            if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            if stop.wait(0.2):
                return None


def _accepted_kwargs(fn, candidate_kwargs: dict[str, Any]) -> dict[str, Any]:
    """Filter optional keyword arguments so both new orchestrators and legacy stubs work."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return {}
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    if has_var_kw:
        return {k: v for k, v in candidate_kwargs.items() if v is not None}
    return {
        k: v
        for k, v in candidate_kwargs.items()
        if v is not None and k in sig.parameters
    }


def build_source_router(path=DB, *, repo_path=None, commit_sha: str | None = None) -> SourceRouter:
    """Bind the 3-way SourceRouter to live runtime DB state, local Git, and hybrid runbooks."""
    def _realtime_status(_query: str, decision) -> dict[str, Any]:
        entity_ids = (decision.metadata or {}).get("entity_ids") or []
        tasks_view = {
            eid: t for eid in entity_ids[:5] if (t := task_store.lookup(eid, path)) is not None
        }
        incidents_view: dict[str, Any] = {}
        if not is_postgres_url(path):
            from guanwei.monitoring import store as monitor_store
            from guanwei.agent import actions as hitl_actions
            monitor_store.initialize(path)
            snap = monitor_store.snapshot(path, limit=10)
            incidents_view = {
                "targets": snap["targets"],
                "open_incidents": [i for i in snap["incidents"] if i.get("recovered_at") is None],
                "pending_actions": len(hitl_actions.list_actions(path, state="pending", limit=20)),
            }
        return {"tasks": tasks_view, **incidents_view}

    def _git_workspace(_query: str, decision) -> dict[str, Any]:
        from guanwei.tools.git_inspector import inspect_git_file_or_blame, inspect_git_recent_diff
        workspace = repo_path or PROJECT_ROOT
        file_refs = (decision.metadata or {}).get("file_refs") or []
        if file_refs:
            first_ref = str(file_refs[0]).split(":", 1)[0].split("#", 1)[0]
            return inspect_git_file_or_blame(workspace, first_ref, center_line=1, radius=15, commit_sha=commit_sha)
        return inspect_git_recent_diff(workspace, file_path=None, commit_sha=commit_sha, max_commits=3)

    def _hybrid_knowledge(query: str) -> dict[str, Any]:
        return retrieve_with_trace(query)

    return SourceRouter(
        realtime_fn=_realtime_status,
        git_fn=_git_workspace,
        knowledge_fn=_hybrid_knowledge,
    )


def _invoke_agent_with_checkpoints(
    path,
    task_id: str,
    subject: str,
    client,
    model: str,
    request: dict[str, Any],
    *,
    ci: bool,
    prior_checkpoints: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    recalled_items = long_term.recall_for_subject(
        path,
        subject,
        error_text=f"{request.get('question', '')}\n{request.get('log', '')[:2000]}",
    )
    recalled = long_term.format_memories(recalled_items)

    def on_step(step_name: str, step_payload: dict[str, Any]) -> None:
        if step_name in prior_checkpoints and prior_checkpoints[step_name] == step_payload:
            return
        task_store.save_checkpoint(path, task_id, step_name, step_payload)

    enable_router = bool(request.get("repo_path") or request.get("multi_agent") or request.get("use_source_router"))
    router_fn = (
        build_source_router(
            path,
            repo_path=request.get("repo_path"),
            commit_sha=request.get("commit_sha"),
        ).retrieve
        if enable_router
        else None
    )

    optional = _accepted_kwargs(
        run_agent,
        {
            "memories": recalled if recalled else None,
            "on_step": on_step,
            "repo_path": request.get("repo_path"),
            "commit_sha": request.get("commit_sha"),
            "knowledge_fn": router_fn,
            "resume_checkpoints": prior_checkpoints if prior_checkpoints else None,
        },
    )

    try:
        result = run_agent(
            client,
            model,
            request["question"],
            request["log"],
            ci=ci,
            **optional,
        )
    except TypeError:
        # Defensive fallback if a custom wrapper advertises **kwargs but rejects optional keys.
        if recalled:
            result = run_agent(client, model, request["question"], request["log"], ci=ci, memories=recalled)
        else:
            result = run_agent(client, model, request["question"], request["log"], ci=ci)

    if prior_checkpoints and isinstance(result, dict) and "resumed_from_steps" not in result:
        result = {**result, "resumed_from_steps": list(prior_checkpoints.keys())}
    return result


def _maybe_propose_hitl_ticket(path, task_id: str, subject: str, request: Any, result: Any) -> None:
    """When diagnosis finishes with high confidence, auto-stage a pending ticket draft for human approval."""
    if not isinstance(request, dict) or not isinstance(result, dict):
        return
    if is_postgres_url(path):
        return
    confidence = str(result.get("confidence", "")).strip().lower()
    auto_flag = bool(request.get("auto_propose_ticket"))
    is_high_conf = (
        auto_flag
        or confidence == "high"
        or result.get("high_confidence") is True
        or bool(result.get("root_cause"))
    )
    if not is_high_conf:
        return
    try:
        from guanwei.agent import actions
        actions.auto_propose_ticket_from_diagnosis(
            path,
            task_id=task_id,
            subject=subject,
            request=request,
            diagnosis=result,
        )
    except Exception:
        pass


def _work_postgres(name: str, stop, pg_url: str) -> None:
    from guanwei.storage.postgres_store import PostgresStore
    store = PostgresStore(pg_url)
    while not stop.is_set():
        def _runner(*, task_id: str, payload: Any, preview: bool, on_step, completed_steps):
            ci = isinstance(payload, dict) and payload.get("ci", False)
            if preview and ci:
                from guanwei.retrieval.ci_context import prepare_ci_context
                return {
                    "preview": True,
                    "model_calls": 0,
                    "question": payload["question"],
                    "notice": "以下为正式诊断首轮可见的日志。本次预览未调用模型。",
                    **prepare_ci_context(payload["log"]),
                }
            if preview:
                return {"preview": True, "messages": payload} if isinstance(payload, list) else {
                    "preview": True,
                    "question": payload["question"],
                    "instructions": INSTRUCTIONS,
                    "tools": LOG_TOOLS,
                    **retrieve_with_trace(payload["question"] + "\n" + payload["log"]),
                }
            with create_client() as client:
                model = os.getenv("OPENAI_MODEL", DEFAULT_MODEL)
                if isinstance(payload, list):
                    return call_model(client, model, payload, 600)
                optional = _accepted_kwargs(
                    run_agent,
                    {
                        "on_step": on_step,
                        "repo_path": payload.get("repo_path"),
                        "commit_sha": payload.get("commit_sha"),
                        "resume_checkpoints": completed_steps if completed_steps else None,
                    },
                )
                return run_agent(client, model, payload["question"], payload["log"], ci=ci, **optional)

        outcome = store.execute_task_outside_transaction(name, _runner)
        if outcome is None:
            stop.wait(0.2)


def work(name, stop, path=DB):
    pg_url = str(path) if is_postgres_url(path) else (get_database_url() if path == DB else None)
    if pg_url:
        _work_postgres(name, stop, pg_url)
        return

    with closing(connect(path)) as db:
        while not stop.is_set():
            job = _retry_busy(stop, task_store.claim, db, name)
            if job is None:
                stop.wait(0.2)
                continue
            task_id, payload, preview = job
            subject = "local"
            request = None
            try:
                request = json.loads(payload)
                ci = isinstance(request, dict) and request.get("ci", False)
                if preview and ci:
                    from guanwei.retrieval.ci_context import prepare_ci_context
                    result = {
                        "preview": True, "model_calls": 0, "question": request["question"],
                        "notice": "以下为正式诊断首轮可见的日志。本次预览未调用模型。",
                        **prepare_ci_context(request["log"]),
                    }
                elif preview:
                    result = {"preview": True, "messages": request} if isinstance(request, list) else {
                        "preview": True, "question": request["question"],
                        "instructions": INSTRUCTIONS, "tools": LOG_TOOLS,
                        **retrieve_with_trace(request["question"] + "\n" + request["log"])
                    }
                else:
                    subject = task_store.task_actor(db, task_id)
                    prior_checkpoints = task_store.get_checkpoints(path, task_id)
                    # Guarantee zero open database transaction on the worker connection during slow LLM calls.
                    if getattr(db, "in_transaction", False):
                        db.commit()
                    with model_context(path, subject, task_id), create_client() as client:
                        model = os.getenv("OPENAI_MODEL", DEFAULT_MODEL)
                        if isinstance(request, list):
                            result = call_model(client, model, request, 600)
                        else:
                            result = _invoke_agent_with_checkpoints(
                                path,
                                task_id,
                                subject,
                                client,
                                model,
                                request,
                                ci=ci,
                                prior_checkpoints=prior_checkpoints,
                            )
                state = "done"
            except Exception as exc:
                state, result = "failed", {"error": type(exc).__name__}
            _retry_busy(stop, task_store.finish, db, task_id, state, result)
            if state == "done" and not preview:
                _maybe_propose_hitl_ticket(path, task_id, subject, request, result)
