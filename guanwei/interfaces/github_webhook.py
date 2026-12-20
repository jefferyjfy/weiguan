"""GitHub Webhook receiver for CI build failures with HMAC-SHA256 verification and Redis guard."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from guanwei.config import (
    DEFAULT_ALERT_DEBOUNCE_SECONDS,
    MAX_CI_LOG_CHARS,
    get_github_settings,
)
from guanwei.security import audit
from guanwei.security.redaction import redact
from guanwei.security.redis_guard import get_redis_guard
from guanwei.storage import database, task_store

router = APIRouter()

FAILURE_CONCLUSIONS = frozenset({"failure", "timed_out", "startup_failure", "action_required"})


def verify_github_signature(raw_body: bytes, signature_header: str | None, secret: str) -> bool:
    """Verify GitHub X-Hub-Signature-256 HMAC-SHA256 digest in constant time."""
    if not secret:
        return False
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    provided_hex = signature_header[len("sha256="):].strip()
    if len(provided_hex) != 64:
        return False
    expected_hex = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(provided_hex.lower(), expected_hex.lower())


def _extract_failure_context(event_name: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    repo_info = payload.get("repository") or {}
    repo_full = str(repo_info.get("full_name") or "").strip()

    if event_name == "workflow_run":
        run = payload.get("workflow_run") or {}
        if run.get("status") != "completed" or run.get("conclusion") not in FAILURE_CONCLUSIONS:
            return None
        workflow_name = str(run.get("name") or payload.get("workflow", {}).get("name") or "CI Workflow")
        branch = str(run.get("head_branch") or "main")
        head_sha = str(run.get("head_sha") or "")
        html_url = str(run.get("html_url") or "")
        run_id = run.get("id")
        raw_log = str(
            payload.get("log")
            or run.get("failure_log")
            or (
                f"STEP {workflow_name}\n"
                f"Repository: {repo_full} (branch={branch}, sha={head_sha})\n"
                f"Workflow run #{run_id} finished with conclusion={run.get('conclusion')}\n"
                f"URL: {html_url}\n"
            )
        )
        return {
            "repo": repo_full or "unknown/repo",
            "workflow": workflow_name,
            "branch": branch,
            "commit_sha": head_sha or None,
            "conclusion": str(run.get("conclusion")),
            "run_url": html_url,
            "log": raw_log[:MAX_CI_LOG_CHARS],
        }

    if event_name in {"workflow_job", "check_run"}:
        obj = payload.get(event_name) or {}
        if obj.get("status") != "completed" or obj.get("conclusion") not in FAILURE_CONCLUSIONS:
            return None
        job_name = str(obj.get("name") or event_name)
        head_sha = str(obj.get("head_sha") or "")
        branch = str(obj.get("head_branch") or "main")
        steps_lines: list[str] = [f"STEP {job_name}"]
        for step in obj.get("steps") or []:
            if isinstance(step, dict):
                steps_lines.append(
                    f"step={step.get('name')} status={step.get('status')} conclusion={step.get('conclusion')}"
                )
        output = obj.get("output") or {}
        if isinstance(output, dict):
            if output.get("title"):
                steps_lines.append(f"ERROR {output['title']}")
            if output.get("summary"):
                steps_lines.append(str(output["summary"]))
            if output.get("text"):
                steps_lines.append(str(output["text"]))
        if payload.get("log"):
            steps_lines.append(str(payload["log"]))
        raw_log = "\n".join(steps_lines) + "\n"
        return {
            "repo": repo_full or "unknown/repo",
            "workflow": job_name,
            "branch": branch,
            "commit_sha": head_sha or None,
            "conclusion": str(obj.get("conclusion")),
            "run_url": str(obj.get("html_url") or ""),
            "log": raw_log[:MAX_CI_LOG_CHARS],
        }

    return None


@router.post("/webhooks/github")
async def github_webhook(request: Request):
    raw_body = await request.body()
    gh_settings = get_github_settings()
    secret = gh_settings["webhook_secret"]
    sig_header = request.headers.get("x-hub-signature-256")

    if secret:
        if not verify_github_signature(raw_body, sig_header, secret):
            raise HTTPException(401, "Invalid or missing X-Hub-Signature-256 webhook signature.")
    elif sig_header is not None and not sig_header.startswith("sha256="):
        raise HTTPException(401, "Malformed X-Hub-Signature-256 header.")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(400, "Webhook body must be valid UTF-8 JSON.") from exc
    if not isinstance(payload, dict):
        raise HTTPException(400, "Webhook JSON payload must be an object.")

    event_name = (request.headers.get("x-github-event") or "").strip().lower()
    delivery_id = (request.headers.get("x-github-delivery") or "").strip()

    if event_name == "ping":
        return {"status": "pong", "zen": redact(str(payload.get("zen", "")))}

    repo_slug = str((payload.get("repository") or {}).get("full_name") or "github").strip()
    guard = get_redis_guard()

    rate_limit = int(os.environ.get("GUANWEI_WEBHOOKS_PER_MINUTE", "60"))
    rate_decision = guard.allow_sliding_window(
        f"webhook:{repo_slug}",
        limit=max(1, rate_limit),
        window_ms=60_000,
    )
    if not rate_decision.allowed:
        retry_sec = max(1, (rate_decision.retry_after_ms + 999) // 1000)
        raise HTTPException(
            429,
            "GitHub Webhook rate limit exceeded.",
            headers={"Retry-After": str(retry_sec)},
        )

    body_hash = hashlib.sha256(raw_body).hexdigest()
    db_path = getattr(request.app.state, "monitor_db", None)
    if db_path is None:
        from guanwei.interfaces import api as api_module
        db_path = api_module.DB
    idemp_scope = f"gh_webhook:{db_path}"

    if delivery_id:
        idemp = guard.claim_idempotency(idemp_scope, delivery_id, body_hash)
        if idemp.status == "CONFLICT":
            raise HTTPException(409, "X-GitHub-Delivery already used with a different webhook payload.")
        if idemp.status == "REPLAY" and idemp.task_id:
            return {"status": "duplicate_delivery", "task_id": idemp.task_id, "delivery_id": delivery_id}

    ctx = _extract_failure_context(event_name, payload)
    if ctx is None:
        if delivery_id:
            guard.complete_idempotency(idemp_scope, delivery_id, body_hash, "ignored")
        return {"status": "ignored", "event": event_name}

    debounce_ttl = int(
        os.environ.get("GUANWEI_ALERT_DEBOUNCE_SECONDS", str(DEFAULT_ALERT_DEBOUNCE_SECONDS))
    )
    debounce_target = f"{ctx['repo']}:{ctx['workflow']}:{ctx['branch']}"
    if debounce_ttl > 0 and not guard.debounce_alert(
        debounce_target,
        ctx["log"],
        ttl_seconds=debounce_ttl,
    ):
        if delivery_id:
            guard.complete_idempotency(idemp_scope, delivery_id, body_hash, "debounced")
        return JSONResponse(
            status_code=202,
            content={
                "status": "debounced",
                "repo": ctx["repo"],
                "workflow": ctx["workflow"],
            },
        )

    question = (
        f"请排查 GitHub 仓库 {ctx['repo']} 工作流 {ctx['workflow']} "
        f"（分支 {ctx['branch']}，结论 {ctx['conclusion']}）的构建失败根因，"
        "引用关键报错行号并结合最近提交变更给出修复方案。"
    )
    database.initialize_all_tables(db_path)
    try:
        task_id = task_store.enqueue(
            question,
            ctx["log"],
            False,
            db_path,
            ci=True,
            idempotency_key=f"gh:{delivery_id}" if delivery_id else None,
            extra={
                "repo": ctx["repo"],
                "commit_sha": ctx["commit_sha"],
                "target": ctx["repo"],
                "run_url": ctx["run_url"],
                "auto_propose_ticket": True,
            },
        )
    except Exception:
        if delivery_id:
            guard.release_idempotency(idemp_scope, delivery_id, body_hash)
        raise

    if delivery_id:
        guard.complete_idempotency(idemp_scope, delivery_id, body_hash, task_id)
    audit.record(db_path, "system:github_webhook", "webhook.enqueue", f"{ctx['repo']}:{task_id}")
    return JSONResponse(
        status_code=202,
        content={
            "status": "enqueued",
            "task_id": task_id,
            "repo": ctx["repo"],
            "workflow": ctx["workflow"],
            "commit_sha": ctx["commit_sha"],
        },
    )
