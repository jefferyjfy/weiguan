import asyncio
import json
from pathlib import Path
from fastapi import Request
from fastapi.responses import FileResponse, StreamingResponse
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from guanwei.config import DB, MAX_CONTEXT_CHARS, MAX_CI_LOG_CHARS
from guanwei.agent.context_builder import build_messages
from guanwei.storage import task_store, database
from guanwei.tasks import worker
from guanwei.interfaces.ci_examples import example_logs
from guanwei.interfaces.knowledge_api import router as knowledge_router
from guanwei.tasks.lifecycle import task_workers

# Preserve the legacy module's configurable DB path for existing local callers.
def connect():
    return database.connect(DB)

def work(name, stop):
    return worker.work(name, stop, DB)

@asynccontextmanager
async def lifespan(app):
    async with task_workers(DB):
        yield

app = FastAPI(title="Guanwei Agent", lifespan=lifespan)
app.include_router(knowledge_router)

@app.get("/ci/examples/{case_id}")
def ci_example(case_id: str):
    try:
        return {"log": example_logs()[case_id]}
    except KeyError:
        raise HTTPException(404, "没有这个 CI 示例。") from None


class TaskInput(BaseModel):
    question: str = Field(min_length=1, max_length=MAX_CONTEXT_CHARS)
    log: str = Field(min_length=1, max_length=MAX_CI_LOG_CHARS,
                     description="CI logs allow 2,000,000 characters. Normal tasks retain the 16,000-character context limit.")
    preview: bool = True
    ci: bool = False

@app.post("/tasks", status_code=202)
def submit(task: TaskInput):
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
    return {"task_id": task_store.enqueue(task.question, task.log, task.preview, DB, ci=task.ci)}

@app.get("/tasks/{task_id}")
def lookup(task_id: str):
    task = task_store.lookup(task_id, DB)
    if task is None:
        raise HTTPException(404, "Unknown task")
    return task

@app.get("/", include_in_schema=False)
def diagnosis_page():
    return FileResponse(Path(__file__).with_name("diagnose.html"))


@app.get("/tasks/{task_id}/events", response_class=StreamingResponse)
async def events(task_id: str, request: Request):
    snapshot = await asyncio.to_thread(lookup, task_id)

    async def snapshots():
        current = snapshot
        last_state = None
        while not await request.is_disconnected():
            if current["state"] != last_state:
                yield "data: " + json.dumps(current, ensure_ascii=False) + "\n\n"
                last_state = current["state"]
            if last_state in {"done", "failed"}:
                return
            await asyncio.sleep(0.5)
            current = await asyncio.to_thread(lookup, task_id)

    return StreamingResponse(snapshots(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/diagnose.js", include_in_schema=False)
def diagnosis_script():
    return FileResponse(Path(__file__).with_name("diagnose.js"), media_type="text/javascript")
