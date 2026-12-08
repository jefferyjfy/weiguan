import json
import os
import sqlite3
from contextlib import closing

from guanwei.config import DB, DEFAULT_MODEL
from guanwei.models.client import create_client, call_model
from guanwei.agent.orchestrator import run_agent
from guanwei.agent.prompts import INSTRUCTIONS
from guanwei.tools.registry import LOG_TOOLS
from guanwei.retrieval.runbooks import retrieve_with_trace
from guanwei.storage.database import connect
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


def work(name, stop, path=DB):
    with closing(connect(path)) as db:
        while not stop.is_set():
            job = _retry_busy(stop, task_store.claim, db, name)
            if job is None:
                stop.wait(0.2)
                continue
            task_id, payload, preview = job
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
                    with model_context(path, subject, task_id), create_client() as client:
                        model = os.getenv("OPENAI_MODEL", DEFAULT_MODEL)
                        if isinstance(request, list):
                            result = call_model(client, model, request, 600)
                        else:
                            recalled = long_term.format_memories(long_term.recall_for_subject(path, subject))
                            if recalled:
                                result = run_agent(client, model, request["question"], request["log"],
                                                   ci=ci, memories=recalled)
                            else:
                                result = run_agent(client, model, request["question"], request["log"], ci=ci)
                state = "done"
            except Exception as exc:
                state, result = "failed", {"error": type(exc).__name__}
            _retry_busy(stop, task_store.finish, db, task_id, state, result)
