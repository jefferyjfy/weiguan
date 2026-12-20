import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256
import json
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from guanwei.agent.context_builder import build_messages
from guanwei.config import DB, MAX_CI_LOG_CHARS, MAX_CONTEXT_CHARS, PUBLIC_LOGS, get_github_settings
from guanwei.interfaces.actions_api import router as actions_router
from guanwei.interfaces.ci_examples import example_logs
from guanwei.interfaces.github_webhook import router as github_webhook_router
from guanwei.interfaces.knowledge_api import router as knowledge_router
from guanwei.interfaces.monitor_api import router as monitor_router
from guanwei.monitoring.service import monitoring
from guanwei.security import limits
from guanwei.security.access import AccessMiddleware, current_principal, load_access
from guanwei.security.redis_guard import get_redis_guard
from guanwei.storage import database, task_store
from guanwei.tasks import worker
from guanwei.tasks.lifecycle import task_workers


# Preserve the legacy module's configurable DB path for existing local callers.
def connect():
    return database.connect(DB)


def work(name, stop):
    return worker.work(name, stop, DB)


@asynccontextmanager
async def lifespan(app):
    app.state.access_policy = load_access()
    app.state.monitor_db = DB
    database.initialize_all_tables(DB)
    async with task_workers(DB), monitoring(app, DB):
        yield


class WebhookAwareAccessMiddleware:
    """Delegate all traffic to AccessMiddleware while allowing HMAC-signed GitHub webhooks."""

    def __init__(self, app):
        self.raw_app = app
        self.access = AccessMiddleware(app)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("path") == "/webhooks/github" and scope.get("method") == "POST":
            # Signed external GitHub webhooks authenticate via X-Hub-Signature-256 HMAC-SHA256.
            if get_github_settings()["webhook_secret"]:
                return await self.raw_app(scope, receive, send)
        return await self.access(scope, receive, send)


app = FastAPI(title="Guanwei Agent", lifespan=lifespan)
app.add_middleware(WebhookAwareAccessMiddleware)
app.include_router(knowledge_router)
app.include_router(monitor_router)
app.include_router(actions_router)
app.include_router(github_webhook_router)


@app.get("/examples/public")
def public_examples():
    """Only serve the short, attributed excerpts prepared by the local importer."""
    try:
        return json.loads((PUBLIC_LOGS / "examples.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []


@app.get("/ci/examples/{case_id}")
def ci_example(case_id: str):
    try:
        return {"log": example_logs()[case_id]}
    except KeyError:
        raise HTTPException(404, "没有这个 CI 示例。") from None


class TaskInput(BaseModel):
    question: str = Field(min_length=1, max_length=MAX_CONTEXT_CHARS)
    log: str = Field(
        min_length=1,
        max_length=MAX_CI_LOG_CHARS,
        description="CI logs allow 2,000,000 characters. Normal tasks retain the 16,000-character context limit.",
    )
    preview: bool = True
    ci: bool = False


def _request_digest_hex(task: TaskInput) -> str:
    payload: dict[str, object] = {"question": task.question, "log": task.log}
    if task.ci:
        payload["ci"] = True
    digest = sha256(b"1" if task.preview else b"0")
    digest.update(json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii"))
    return digest.hexdigest()


@app.post("/tasks", status_code=202, responses={
    409: {"description": "Idempotency-Key already used with different task inputs"},
})
def submit(
    task: TaskInput,
    idempotency_key: Annotated[str | None, Header(
        alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^[!-~]+$",
        description="Unique client key for retries within the submitting user's task history.",
    )] = None,
):
    principal = current_principal()
    try:
        limits.check_submit(DB, principal.subject)
    except limits.RateLimited as exc:
        raise HTTPException(429, "本分钟提交次数达到上限，请稍后重试。", headers={"Retry-After": "60"}) from exc
    try:
        if task.ci:
            # Do not build a numbered copy of the full CI log for the model.
            if not task.question.strip() or not task.log.strip():
                raise ValueError("问题和日志都不能为空。")
        else:
            if len(task.log) > MAX_CONTEXT_CHARS:
                raise ValueError("普通日志超过 16000 字符上限。")
            build_messages(task.question, task.log)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

    guard = get_redis_guard()
    owner_scope = None if principal.local else principal.subject
    redis_scope = f"{DB}:{owner_scope or 'local'}"
    req_hash_hex: str | None = None
    claimed_new = False

    if idempotency_key is not None:
        req_hash_hex = _request_digest_hex(task)
        decision = guard.claim_idempotency(redis_scope, idempotency_key, req_hash_hex)
        if decision.status == "CONFLICT":
            raise HTTPException(409, "Idempotency-Key already used with different task inputs")
        if decision.status == "REPLAY" and decision.task_id:
            if task_store.lookup(decision.task_id, DB) is not None:
                return {"task_id": decision.task_id}
        claimed_new = decision.status == "NEW"

    try:
        task_id = task_store.enqueue(
            task.question,
            task.log,
            task.preview,
            DB,
            ci=task.ci,
            idempotency_key=idempotency_key,
            subject=owner_scope,
        )
    except task_store.IdempotencyConflict as exc:
        if claimed_new and idempotency_key and req_hash_hex:
            guard.release_idempotency(redis_scope, idempotency_key, req_hash_hex)
        raise HTTPException(409, str(exc)) from exc
    except Exception:
        if claimed_new and idempotency_key and req_hash_hex:
            guard.release_idempotency(redis_scope, idempotency_key, req_hash_hex)
        raise

    if idempotency_key is not None and req_hash_hex is not None:
        guard.complete_idempotency(redis_scope, idempotency_key, req_hash_hex, task_id)
    return {"task_id": task_id}


def _authorize_task_read(task_id: str) -> dict:
    principal = current_principal()
    if not principal.local:
        scope = task_store.task_access(task_id, DB)
        if scope is None:
            raise HTTPException(404, "Unknown task")
        owner, target = scope
        if owner != principal.subject and (target is None or not principal.can_view(target)):
            raise HTTPException(404, "Unknown task")
    task = task_store.lookup(task_id, DB)
    if task is None:
        raise HTTPException(404, "Unknown task")
    return task


@app.get("/tasks/{task_id}")
def lookup(task_id: str):
    return _authorize_task_read(task_id)


@app.get("/", include_in_schema=False)
def diagnosis_page():
    return FileResponse(Path(__file__).with_name("diagnose.html"))


def _parse_last_event_id(header_val: str | None, query_val: int | None) -> int:
    if header_val is not None and header_val.strip():
        raw = header_val.strip()
        try:
            parsed = int(raw)
        except ValueError as exc:
            raise HTTPException(422, "Last-Event-ID must be a non-negative integer") from exc
        if parsed < 0:
            raise HTTPException(422, "Last-Event-ID must be a non-negative integer")
        return parsed
    if query_val is not None:
        return query_val
    return 0


@app.get("/tasks/{task_id}/events", response_class=StreamingResponse)
async def events(
    task_id: str,
    request: Request,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
    after_id: Annotated[int | None, Query(ge=0, description="Optional fallback cursor when Last-Event-ID header cannot be set.")] = None,
):
    initial_snapshot = await asyncio.to_thread(_authorize_task_read, task_id)
    start_cursor = _parse_last_event_id(last_event_id, after_id)

    async def event_stream():
        cursor = start_cursor
        emitted_any = False
        last_fallback_state = None

        while not await request.is_disconnected():
            batch = await asyncio.to_thread(task_store.list_events, DB, task_id, after_id=cursor)
            current = await asyncio.to_thread(task_store.lookup, task_id, DB)
            if current is None:
                return

            if batch:
                for idx, ev in enumerate(batch):
                    cursor = ev["id"]
                    payload = {
                        "event_id": ev["id"],
                        "event": ev["event"],
                        "step": ev["step"],
                        "worker": current["worker"],
                        **ev["data"],
                    }
                    if ev["event"] in {"done", "failed"} and "result" not in payload:
                        payload["result"] = current["result"]
                    yield f"id: {ev['id']}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                    emitted_any = True

                    is_last = idx == len(batch) - 1
                    if is_last and ev["event"] in {"done", "failed"} and current["state"] in {"done", "failed"}:
                        return
            else:
                # Legacy rows inserted directly into tasks without task_events still stream cleanly,
                # and reconnected clients that already consumed the terminal event exit immediately.
                if start_cursor > 0 and current["state"] in {"done", "failed"}:
                    all_ev = await asyncio.to_thread(task_store.list_events, DB, task_id, after_id=0)
                    if all_ev and start_cursor >= all_ev[-1]["id"]:
                        return
                if not emitted_any and start_cursor == 0 and current["state"] != last_fallback_state:
                    yield "data: " + json.dumps(current, ensure_ascii=False) + "\n\n"
                    last_fallback_state = current["state"]
                    if current["state"] in {"done", "failed"}:
                        return
                elif current["state"] in {"done", "failed"}:
                    if current["state"] != last_fallback_state:
                        yield "data: " + json.dumps(current, ensure_ascii=False) + "\n\n"
                    return

            await asyncio.sleep(0.15)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/diagnose.js", include_in_schema=False)
def diagnosis_script():
    return FileResponse(Path(__file__).with_name("diagnose.js"), media_type="text/javascript")
