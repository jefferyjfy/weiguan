"""Model Context Protocol (MCP) stdio server for Guanwei Agent.

Exposes Guanwei's hybrid operations knowledge retrieval, local CI log preview,
monitoring status snapshot, asynchronous diagnosis submission, task status &
checkpoint query, and human-in-the-loop ticket confirmation over standard
JSON-RPC 2.0 stdio so external IDE agents (e.g. Cursor, Claude Desktop) can
integrate safely with full credential redaction and audit logging.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from guanwei.agent import actions as hitl_actions
from guanwei.config import DB, MAX_CI_LOG_CHARS, MAX_CONTEXT_CHARS
from guanwei.monitoring import store as monitor_store
from guanwei.retrieval.ci_context import prepare_ci_context
from guanwei.retrieval.hybrid_search import search as search_knowledge_index
from guanwei.security import audit, limits
from guanwei.security.redaction import redact, redact_data
from guanwei.storage import database, task_store
from guanwei.storage.knowledge_index import ROOT as KNOWLEDGE_ROOT

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "guanwei-agent", "version": "1.1.0"}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "search_knowledge",
        "description": (
            "Search the Chinese operations knowledge base using hybrid "
            "vector + BM25 RRF retrieval and ONNX BGE Reranker score gating."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1, "description": "Search query text."},
                "threshold": {
                    "type": "number",
                    "minimum": 0.0,
                    "maximum": 1.0,
                    "description": "Optional reranker confidence gate (default 0.5).",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "preview_ci_log",
        "description": (
            "Denoise a long CI/service log locally and return line-numbered "
            "exception stacktraces and high-signal evidence without calling an LLM."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "log": {"type": "string", "minLength": 1, "description": "Raw log text to inspect."},
            },
            "required": ["log"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_monitor_status",
        "description": "Read a redacted snapshot of monitored targets, incidents, and recent alert events.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "default": 20,
                    "description": "Maximum number of incidents/events to return.",
                },
                "targets": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "description": "Optional list of target service names to filter.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "submit_diagnosis",
        "description": (
            "Enqueue an asynchronous incident diagnosis task into Guanwei's queue "
            "with credential redaction and optional Idempotency-Key deduplication."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "minLength": 1, "description": "Diagnostic question."},
                "log": {"type": "string", "minLength": 1, "description": "Log text to diagnose."},
                "ci": {"type": "boolean", "default": True, "description": "Use CI adaptive routing."},
                "preview": {"type": "boolean", "default": True, "description": "Local preview only when true."},
                "idempotency_key": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 128,
                    "description": "Optional retry deduplication key.",
                },
            },
            "required": ["question", "log"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_task_status",
        "description": (
            "Query the execution state, saved step checkpoints, and redacted diagnosis result "
            "of a submitted troubleshooting task."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "minLength": 1, "description": "Task identifier returned by submit_diagnosis."},
            },
            "required": ["task_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_pending_tickets",
        "description": "List human-in-the-loop pending or executed ticket drafts and remediation actions.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "state": {
                    "type": "string",
                    "enum": ["pending", "approved", "rejected", "executed", "failed"],
                    "description": "Optional state filter (defaults to pending).",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "default": 20,
                    "description": "Maximum number of actions to return.",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "confirm_ticket_action",
        "description": (
            "Approve or reject a pending ticket draft or probe-recheck action. "
            "Approving a ticket draft creates a redacted GitHub Issue (or local ticket) "
            "and records the confirmed root cause into the error-signature experience base."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action_id": {"type": "string", "minLength": 1, "description": "Pending action ID to decide."},
                "decision": {
                    "type": "string",
                    "enum": ["approve", "reject"],
                    "default": "approve",
                    "description": "Operator decision ('approve' or 'reject').",
                },
                "decided_by": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Optional operator identifier confirming the action.",
                },
            },
            "required": ["action_id"],
            "additionalProperties": False,
        },
    },
]


class MCPServer:
    """Stateless JSON-RPC 2.0 MCP server delegating directly to Guanwei modules."""

    def __init__(self, db_path: Path = DB, knowledge_root: Path = KNOWLEDGE_ROOT, actor: str = "local"):
        self.db_path = Path(db_path)
        self.knowledge_root = Path(knowledge_root)
        self.actor = actor

    def _audit(self, action: str, resource: str) -> None:
        try:
            audit.record(self.db_path, self.actor, action, resource)
        except Exception:
            pass

    def call_tool(self, name: str, arguments: dict[str, Any] | None) -> tuple[dict[str, Any], bool]:
        args = arguments or {}
        if not isinstance(args, dict):
            return {"error": "Tool arguments must be a JSON object."}, True

        try:
            if name == "search_knowledge":
                query = args.get("query")
                if not isinstance(query, str) or not query.strip():
                    return {"error": "query must be a non-empty string."}, True
                threshold = args.get("threshold")
                if threshold is not None and (isinstance(threshold, bool) or not isinstance(threshold, (int, float))):
                    return {"error": "threshold must be a number between 0 and 1."}, True
                result = search_knowledge_index(query.strip(), root=self.knowledge_root, threshold=threshold)
                self._audit("mcp.search_knowledge", redact(query.strip())[:80])
                return redact_data({
                    "query": result["query"],
                    "generation": result["generation"],
                    "sources": result["sources"],
                }), False

            if name == "preview_ci_log":
                log = args.get("log")
                if not isinstance(log, str) or not log.strip():
                    return {"error": "log must be a non-empty string."}, True
                if len(log) > MAX_CI_LOG_CHARS:
                    return {"error": f"log exceeds {MAX_CI_LOG_CHARS} characters."}, True
                result = prepare_ci_context(redact(log))
                self._audit("mcp.preview_ci_log", f"chars:{len(log)}")
                return redact_data(result), False

            if name == "get_monitor_status":
                limit = args.get("limit", 20)
                if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
                    return {"error": "limit must be an integer between 1 and 100."}, True
                targets = args.get("targets")
                if targets is not None and (
                    not isinstance(targets, list) or not all(isinstance(t, str) and t.strip() for t in targets)
                ):
                    return {"error": "targets must be a list of non-empty strings."}, True
                monitor_store.initialize(self.db_path)
                snap = monitor_store.snapshot(self.db_path, limit=limit, targets=targets)
                self._audit("mcp.get_monitor_status", ",".join(targets) if targets else "*")
                return redact_data(snap), False

            if name == "submit_diagnosis":
                question = args.get("question")
                log = args.get("log")
                ci = args.get("ci", True)
                preview = args.get("preview", True)
                idempotency_key = args.get("idempotency_key")
                if not isinstance(question, str) or not question.strip():
                    return {"error": "question must be a non-empty string."}, True
                if not isinstance(log, str) or not log.strip():
                    return {"error": "log must be a non-empty string."}, True
                if not isinstance(ci, bool) or not isinstance(preview, bool):
                    return {"error": "ci and preview must be booleans."}, True
                max_len = MAX_CI_LOG_CHARS if ci else MAX_CONTEXT_CHARS
                if len(question) > MAX_CONTEXT_CHARS or len(log) > max_len:
                    return {"error": f"Input exceeds allowed length ({max_len} chars)."}, True
                if idempotency_key is not None and (not isinstance(idempotency_key, str) or not idempotency_key.strip()):
                    return {"error": "idempotency_key must be a non-empty string."}, True
                database.initialize(self.db_path)
                limits.check_submit(self.db_path, self.actor)
                task_id = task_store.enqueue(
                    question,
                    log,
                    preview,
                    self.db_path,
                    ci=ci,
                    idempotency_key=idempotency_key,
                    subject=None if self.actor == "local" else self.actor,
                )
                self._audit("mcp.submit_diagnosis", task_id)
                return {"task_id": task_id, "state": "queued"}, False

            if name == "get_task_status":
                task_id = args.get("task_id")
                if not isinstance(task_id, str) or not task_id.strip():
                    return {"error": "task_id must be a non-empty string."}, True
                clean_id = task_id.strip()
                database.initialize(self.db_path)
                task = task_store.lookup(clean_id, self.db_path)
                if task is None:
                    return {"error": f"Unknown task: {clean_id}"}, True
                checkpoints = task_store.get_checkpoints(self.db_path, clean_id)
                self._audit("mcp.get_task_status", clean_id)
                return redact_data({
                    "task_id": clean_id,
                    "state": task["state"],
                    "worker": task["worker"],
                    "completed_steps": list(checkpoints.keys()),
                    "checkpoints": checkpoints,
                    "result": task["result"],
                }), False

            if name == "list_pending_tickets":
                state = args.get("state", "pending")
                if state is not None and (not isinstance(state, str) or state not in hitl_actions.VALID_STATES):
                    return {"error": "Invalid action state filter."}, True
                limit = args.get("limit", 20)
                if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
                    return {"error": "limit must be an integer between 1 and 100."}, True
                items = hitl_actions.list_actions(self.db_path, state=state, limit=limit)
                self._audit("mcp.list_pending_tickets", state or "*")
                return redact_data({"actions": items}), False

            if name == "confirm_ticket_action":
                action_id = args.get("action_id")
                if not isinstance(action_id, str) or not action_id.strip():
                    return {"error": "action_id must be a non-empty string."}, True
                decision = args.get("decision", "approve")
                if decision not in {"approve", "reject"}:
                    return {"error": "decision must be 'approve' or 'reject'."}, True
                decided_by = args.get("decided_by") or self.actor
                if not isinstance(decided_by, str) or not decided_by.strip():
                    return {"error": "decided_by must be a non-empty string."}, True

                clean_action_id = action_id.strip()
                if decision == "approve":
                    outcome = hitl_actions.approve_and_execute(self.db_path, clean_action_id, decided_by.strip())
                else:
                    outcome = hitl_actions.reject(self.db_path, clean_action_id, decided_by.strip())
                if outcome is None:
                    return {"error": f"Unknown action: {clean_action_id}"}, True
                self._audit(f"mcp.confirm_ticket.{decision}", clean_action_id)
                return redact_data(outcome), False

            return {"error": f"Unknown tool: {name}"}, True
        except (
            task_store.IdempotencyConflict,
            hitl_actions.ActionConflict,
            limits.RateLimited,
            ValueError,
            FileNotFoundError,
        ) as exc:
            return {"error": redact(str(exc))}, True
        except Exception as exc:
            return {"error": f"Tool execution failed ({type(exc).__name__})."}, True

    def handle_request(self, message: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _error_response(None, -32600, "Invalid JSON-RPC 2.0 request")

        req_id = message.get("id")
        method = message.get("method")
        params = message.get("params") or {}

        # Notifications have no id and must not receive a response.
        if req_id is None:
            return None

        if method == "initialize":
            client_version = params.get("protocolVersion") if isinstance(params, dict) else None
            version = client_version if isinstance(client_version, str) and client_version else PROTOCOL_VERSION
            return _ok_response(
                req_id,
                {
                    "protocolVersion": version,
                    "capabilities": {"tools": {}},
                    "serverInfo": SERVER_INFO,
                },
            )
        if method == "ping":
            return _ok_response(req_id, {})
        if method == "tools/list":
            return _ok_response(req_id, {"tools": TOOLS})
        if method == "tools/call":
            if not isinstance(params, dict) or not isinstance(params.get("name"), str):
                return _error_response(req_id, -32602, "tools/call requires a string tool name")
            payload, is_error = self.call_tool(params["name"], params.get("arguments"))
            return _ok_response(
                req_id,
                {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                    "isError": is_error,
                },
            )
        return _error_response(req_id, -32601, f"Method not found: {method}")

    def serve_stdio(self, stdin=None, stdout=None) -> None:
        in_stream = stdin or sys.stdin
        out_stream = stdout or sys.stdout
        for raw_line in in_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                response = _error_response(None, -32700, "Parse error")
            else:
                response = self.handle_request(message)
            if response is not None:
                out_stream.write(json.dumps(response, ensure_ascii=False) + "\n")
                out_stream.flush()


def _ok_response(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _error_response(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


if __name__ == "__main__":
    MCPServer().serve_stdio()
