"""Human-in-the-loop (HITL) action proposal, atomic approval, GitHub Issues creation, and probe recheck."""
from __future__ import annotations

import asyncio
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
from threading import Thread
from time import time
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx

from guanwei.config import DB, get_github_settings
from guanwei.memory import long_term
from guanwei.monitoring import probes, store as monitor_store
from guanwei.monitoring.config import load_config
from guanwei.security import audit
from guanwei.security.redaction import redact, redact_data
from guanwei.security.redis_guard import normalize_error_signature
from guanwei.storage import task_store
from guanwei.storage.database import connect

ALLOWED_ACTIONS = frozenset({"rerun_probe", "save_confirmed_memory", "create_ticket_draft"})
VALID_STATES = frozenset({"pending", "approved", "rejected", "executed", "failed"})
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class ActionConflict(ValueError):
    """Raised when an action was already approved, rejected, or executed."""


def initialize(path: Path = DB) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""
            CREATE TABLE IF NOT EXISTS pending_actions (
                id TEXT PRIMARY KEY,
                task_id TEXT,
                target TEXT,
                action_type TEXT NOT NULL CHECK (
                    action_type IN ('rerun_probe', 'save_confirmed_memory', 'create_ticket_draft')
                ),
                params_json TEXT NOT NULL,
                reason TEXT NOT NULL,
                state TEXT NOT NULL CHECK (
                    state IN ('pending', 'approved', 'rejected', 'executed', 'failed')
                ),
                proposed_by TEXT NOT NULL,
                created_at REAL NOT NULL,
                decided_by TEXT,
                decided_at REAL,
                result_json TEXT
            )""")
        db.execute("""
            CREATE INDEX IF NOT EXISTS pending_actions_state
                ON pending_actions(state, created_at DESC)""")
        db.execute("""
            CREATE TABLE IF NOT EXISTS incident_tickets (
                id TEXT PRIMARY KEY,
                action_id TEXT UNIQUE,
                task_id TEXT,
                target TEXT,
                repo TEXT,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                evidence_lines_json TEXT NOT NULL,
                error_signature TEXT,
                provider TEXT NOT NULL CHECK (provider IN ('github', 'local_db')),
                issue_number INTEGER,
                issue_url TEXT NOT NULL,
                status TEXT NOT NULL,
                created_by TEXT NOT NULL,
                created_at REAL NOT NULL
            )""")
        db.execute("""
            CREATE INDEX IF NOT EXISTS incident_tickets_target
                ON incident_tickets(target, created_at DESC)""")


def _format_row(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "task_id": row["task_id"],
        "target": row["target"],
        "action_type": row["action_type"],
        "params": redact_data(json.loads(row["params_json"])),
        "reason": redact(row["reason"]),
        "state": row["state"],
        "proposed_by": row["proposed_by"],
        "created_at": row["created_at"],
        "decided_by": row["decided_by"],
        "decided_at": row["decided_at"],
        "result": redact_data(json.loads(row["result_json"])) if row["result_json"] else None,
    }


def _format_ticket_row(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "action_id": row["action_id"],
        "task_id": row["task_id"],
        "target": row["target"],
        "repo": row["repo"],
        "title": redact(row["title"]),
        "body": redact(row["body"]),
        "evidence_lines": redact_data(json.loads(row["evidence_lines_json"])),
        "error_signature": row["error_signature"],
        "provider": row["provider"],
        "issue_number": row["issue_number"],
        "issue_url": row["issue_url"],
        "status": row["status"],
        "created_by": row["created_by"],
        "created_at": row["created_at"],
    }


def get_ticket(path: Path, ticket_id: str) -> dict | None:
    db_path = Path(path)
    if not db_path.exists():
        return None
    with closing(connect(db_path)) as db:
        db.row_factory = sqlite3.Row
        exists = db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='incident_tickets'"
        ).fetchone()
        if not exists:
            return None
        row = db.execute("SELECT * FROM incident_tickets WHERE id=?", (ticket_id,)).fetchone()
        return _format_ticket_row(row) if row is not None else None


def list_tickets(path: Path, *, target: str | None = None, limit: int = 50) -> list[dict]:
    db_path = Path(path)
    if not db_path.exists():
        return []
    with closing(connect(db_path)) as db:
        db.row_factory = sqlite3.Row
        exists = db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='incident_tickets'"
        ).fetchone()
        if not exists:
            return []
        cap = max(1, min(int(limit), 200))
        if target:
            rows = db.execute(
                "SELECT * FROM incident_tickets WHERE target=? ORDER BY created_at DESC LIMIT ?",
                (target.strip(), cap),
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT * FROM incident_tickets ORDER BY created_at DESC LIMIT ?",
                (cap,),
            ).fetchall()
    return [_format_ticket_row(r) for r in rows]


def propose(
    path: Path,
    action_type: str,
    params: dict,
    reason: str,
    *,
    task_id: str | None = None,
    target: str | None = None,
    proposed_by: str = "agent",
    now: float | None = None,
) -> dict:
    if action_type not in ALLOWED_ACTIONS:
        raise ValueError(f"Unsupported action_type: {action_type}")
    if not isinstance(params, dict):
        raise ValueError("params must be a JSON object")
    clean_reason = redact(reason.strip()) if isinstance(reason, str) else ""
    if not clean_reason:
        raise ValueError("reason must be non-empty")

    safe_params = redact_data(params)
    action_id = uuid4().hex
    ts = time() if now is None else float(now)
    initialize(path)
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            """INSERT INTO pending_actions(
                   id, task_id, target, action_type, params_json, reason,
                   state, proposed_by, created_at
               ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)""",
            (
                action_id,
                task_id,
                target.strip() if isinstance(target, str) and target.strip() else None,
                action_type,
                json.dumps(safe_params, ensure_ascii=False),
                clean_reason[:500],
                proposed_by,
                ts,
            ),
        )
        audit.record_db(db, proposed_by, "action.propose", f"{action_type}:{action_id}")
    return get_action(path, action_id)


def auto_propose_ticket_from_diagnosis(
    path: Path,
    *,
    task_id: str,
    subject: str,
    request: dict[str, Any],
    diagnosis: dict[str, Any],
    now: float | None = None,
) -> dict | None:
    """Automatically create one pending ticket draft when a high-confidence diagnosis completes."""
    initialize(path)
    with closing(connect(path)) as db:
        prior = db.execute(
            "SELECT id FROM pending_actions WHERE task_id=? AND action_type='create_ticket_draft'",
            (task_id,),
        ).fetchone()
    if prior is not None:
        return get_action(path, prior[0])

    target = request.get("target")
    if not target and isinstance(subject, str) and subject.startswith("monitor:"):
        target = subject.removeprefix("monitor:")

    root_cause = redact(
        str(diagnosis.get("root_cause") or diagnosis.get("answer") or "High-confidence incident root cause")
    ).strip()
    if not root_cause:
        return None

    evidence_lines: list[str] = []
    for item in diagnosis.get("ci_evidence") or diagnosis.get("evidence_lines") or []:
        if isinstance(item, dict) and "line" in item:
            evidence_lines.append(f"L{item['line']} {redact(str(item.get('text', '')))}")
        elif isinstance(item, str):
            evidence_lines.append(redact(item))
        if len(evidence_lines) >= 8:
            break
    if not evidence_lines and isinstance(request.get("log"), str):
        for idx, line in enumerate(redact(request["log"]).splitlines()[:5], 1):
            if line.strip():
                evidence_lines.append(f"L{idx} {line.strip()[:240]}")

    title_prefix = f"[{target}] " if target else ""
    first_line = root_cause.splitlines()[0][:100]
    params = {
        "title": f"{title_prefix}故障诊断待办：{first_line}",
        "summary": root_cause[:800],
        "evidence_lines": evidence_lines,
        "repo": request.get("repo"),
        "error_text": f"{root_cause}\n" + "\n".join(evidence_lines),
    }
    return propose(
        path,
        "create_ticket_draft",
        params,
        reason=f"高置信排障完成（任务 {task_id[:12]}），待人工确认后提单",
        task_id=task_id,
        target=target,
        proposed_by="agent",
        now=now,
    )


def get_action(path: Path, action_id: str) -> dict | None:
    db_path = Path(path)
    if not db_path.exists():
        return None
    with closing(connect(db_path)) as db:
        db.row_factory = sqlite3.Row
        exists = db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='pending_actions'"
        ).fetchone()
        if not exists:
            return None
        row = db.execute("SELECT * FROM pending_actions WHERE id=?", (action_id,)).fetchone()
        return _format_row(row) if row is not None else None


def list_actions(
    path: Path,
    *,
    state: str | None = None,
    targets: frozenset[str] | set[str] | list[str] | None = None,
    limit: int = 50,
) -> list[dict]:
    if state is not None and state not in VALID_STATES:
        raise ValueError(f"Invalid state: {state}")
    db_path = Path(path)
    if not db_path.exists():
        return []
    clauses: list[str] = []
    params: list[object] = []
    if state is not None:
        clauses.append("state=?")
        params.append(state)
    if targets is not None:
        names = tuple(dict.fromkeys(targets))
        if not names:
            clauses.append("target IS NULL")
        else:
            placeholders = ",".join("?" for _ in names)
            clauses.append(f"(target IS NULL OR target IN ({placeholders}))")
            params.extend(names)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(int(limit), 200)))
    with closing(connect(db_path)) as db:
        db.row_factory = sqlite3.Row
        exists = db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='pending_actions'"
        ).fetchone()
        if not exists:
            return []
        rows = db.execute(
            f"SELECT * FROM pending_actions{where} ORDER BY created_at DESC, rowid DESC LIMIT ?",
            params,
        ).fetchall()
        return [_format_row(r) for r in rows]


def reject(path: Path, action_id: str, decided_by: str, *, now: float | None = None) -> dict | None:
    actor = decided_by.strip() if isinstance(decided_by, str) else ""
    if not actor:
        raise ValueError("decided_by must be non-empty")
    initialize(path)
    ts = time() if now is None else float(now)
    with closing(connect(path)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT state FROM pending_actions WHERE id=?", (action_id,)).fetchone()
        if row is None:
            return None
        if row["state"] != "pending":
            raise ActionConflict(f"Action {action_id} is already {row['state']}.")
        db.execute(
            "UPDATE pending_actions SET state='rejected', decided_by=?, decided_at=? WHERE id=? AND state='pending'",
            (actor, ts, action_id),
        )
        audit.record_db(db, actor, "action.reject", action_id)
    return get_action(path, action_id)


def _extract_ticket_evidence(path: Path, action: dict) -> list[str]:
    params = action["params"]
    lines: list[str] = []
    raw_ev = params.get("evidence_lines")
    if isinstance(raw_ev, list):
        for entry in raw_ev:
            if isinstance(entry, dict) and "line" in entry:
                lines.append(f"L{entry['line']} {redact(str(entry.get('text', '')))}")
            elif entry is not None:
                lines.append(redact(str(entry)))
    if not lines and isinstance(params.get("log_excerpt"), str):
        for idx, line in enumerate(redact(params["log_excerpt"]).splitlines(), 1):
            if line.strip():
                lines.append(f"L{idx} {line.strip()}")
    if not lines and action.get("task_id"):
        task = task_store.lookup(action["task_id"], path)
        if task and isinstance(task.get("result"), dict):
            for hit in (task["result"].get("ci_evidence") or [])[:6]:
                if isinstance(hit, dict) and "line" in hit:
                    lines.append(f"L{hit['line']} {redact(str(hit.get('text', '')))}")
    return lines[:12]


def _compose_issue_markdown(
    *,
    action: dict,
    summary: str,
    evidence_lines: list[str],
    decided_by: str,
) -> str:
    sections = [
        "## 故障根因与诊断摘要",
        redact(summary),
    ]
    if action.get("target"):
        sections.extend(["", f"- **关联服务/目标**: `{redact(str(action['target']))}`"])
    if action.get("task_id"):
        sections.append(f"- **诊断任务编号**: `{redact(str(action['task_id']))}`")
    sections.append(f"- **人工审批确认人**: `{redact(decided_by)}`")

    if evidence_lines:
        sections.extend(
            [
                "",
                "## 脱敏报错行号证据",
                "```text",
                *[redact(line) for line in evidence_lines],
                "```",
            ]
        )
    remediation = action["params"].get("remediation") or action["params"].get("fix_suggestion")
    if remediation:
        sections.extend(["", "## 建议修复措施", redact(str(remediation))])
    return "\n".join(sections)


def _create_github_issue(
    *,
    repo: str,
    token: str,
    api_base: str,
    title: str,
    body: str,
    labels: list[str] | None = None,
    http_transport: httpx.BaseTransport | None = None,
) -> tuple[int, str]:
    if not _REPO_SLUG_RE.match(repo):
        raise ValueError(f"Invalid GitHub repository slug: {repo!r}")
    owner, repo_name = repo.split("/", 1)
    url = f"{api_base.rstrip('/')}/repos/{owner}/{repo_name}/issues"
    payload: dict[str, Any] = {"title": redact(title), "body": redact(body)}
    if labels:
        payload["labels"] = [redact(str(lb))[:50] for lb in labels if str(lb).strip()]

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "guanwei-agent-hitl/0.2",
    }
    client_kwargs: dict[str, Any] = {"timeout": 15.0, "trust_env": False}
    if http_transport is not None:
        client_kwargs["transport"] = http_transport

    with httpx.Client(**client_kwargs) as client:
        response = client.post(url, headers=headers, json=payload)

    if response.status_code not in (200, 201):
        raise RuntimeError(f"GitHub Issues API returned HTTP {response.status_code}")
    data = response.json()
    issue_number = int(data["number"])
    issue_url = str(data.get("html_url") or data.get("url") or f"https://github.com/{repo}/issues/{issue_number}")
    return issue_number, issue_url


def _run_probe_coro_sync(target_obj) -> tuple[bool, str]:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(probes.probe_async(target_obj))

    box: dict[str, Any] = {}

    def _runner():
        try:
            box["result"] = asyncio.run(probes.probe_async(target_obj))
        except BaseException as exc:
            box["error"] = exc

    t = Thread(target=_runner, daemon=True)
    t.start()
    t.join(timeout=max(5.0, float(target_obj.timeout) + 3.0))
    if "error" in box:
        raise box["error"]
    if "result" not in box:
        raise TimeoutError("Probe execution timed out")
    return box["result"]


def _execute_rerun_probe(path: Path, action: dict, decided_by: str, *, now: float) -> dict[str, Any]:
    params = action["params"]
    target_name = (action["target"] or params.get("target") or "").strip()
    if not target_name:
        raise ValueError("rerun_probe requires a target name")

    target_obj = None
    failures_threshold = int(params.get("failure_threshold", 3))
    recovery_threshold = int(params.get("recovery_threshold", 1))
    channel = str(params.get("notification_channel", "log"))

    if params.get("url"):
        log_file = Path(params["log_file"]) if params.get("log_file") else None
        target_obj = SimpleNamespace(
            name=target_name,
            url=str(params["url"]),
            timeout=float(params.get("timeout", 5.0)),
            log_file=log_file,
        )
    else:
        try:
            cfg, _ = load_config()
        except Exception:
            cfg = None
        if cfg is not None:
            failures_threshold = cfg.failure_threshold
            recovery_threshold = cfg.recovery_threshold
            channel = cfg.notification_channel
            for item in cfg.targets:
                if item.name == target_name:
                    target_obj = item
                    break

    if target_obj is None:
        raise ValueError(f"No probe endpoint URL configured for target '{target_name}'")

    healthy, evidence = _run_probe_coro_sync(target_obj)
    safe_evidence = redact(evidence)
    monitor_store.initialize(path)
    before_snap = monitor_store.snapshot(path, targets=[target_name])
    was_open = bool(before_snap["targets"] and before_snap["targets"][0].get("open_incident_id") is not None)

    # Human-confirmed probe recheck advances incident health state immediately.
    effective_recoveries = int(params["recovery_threshold"]) if "recovery_threshold" in params else (
        1 if (healthy and was_open and params.get("immediate_recover", True)) else recovery_threshold
    )
    monitor_store.record(
        path,
        target_name,
        healthy,
        safe_evidence,
        failures=max(1, failures_threshold),
        recoveries=max(1, effective_recoveries),
        now=now,
        live_diagnosis=False,
        notification_channel=channel if channel in {"log", "feishu"} else "log",
    )
    after_snap = monitor_store.snapshot(path, targets=[target_name])
    still_open = bool(after_snap["targets"] and after_snap["targets"][0].get("open_incident_id") is not None)
    return {
        "status": "probe_executed",
        "target": target_name,
        "healthy": bool(healthy),
        "evidence": safe_evidence,
        "incident_recovered": bool(was_open and not still_open),
        "open_incident_id": after_snap["targets"][0]["open_incident_id"] if after_snap["targets"] else None,
        "checked_by": decided_by,
    }


def _execute_create_ticket(
    path: Path,
    action: dict,
    decided_by: str,
    *,
    now: float,
    http_transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    params = action["params"]
    target = action["target"] or params.get("target")
    safe_title = redact(
        str(params.get("title") or f"Incident follow-up: {target or 'general'}")
    ).strip()[:240]
    safe_summary = redact(str(params.get("summary") or action["reason"])).strip()
    evidence_lines = _extract_ticket_evidence(path, action)
    issue_body = _compose_issue_markdown(
        action=action,
        summary=safe_summary,
        evidence_lines=evidence_lines,
        decided_by=decided_by,
    )

    gh = get_github_settings()
    repo = str(params.get("repo") or gh["repo"] or "").strip()
    token = gh["token"]

    ticket_id = uuid4().hex
    labels = params.get("labels") if isinstance(params.get("labels"), list) else ["incident", "guanwei-hitl"]

    if token and repo:
        issue_number, issue_url = _create_github_issue(
            repo=repo,
            token=token,
            api_base=gh["api_base"],
            title=safe_title,
            body=issue_body,
            labels=labels,
            http_transport=http_transport,
        )
        provider = "github"
        ticket_status = "github_issue_created"
    else:
        issue_number = None
        issue_url = f"local://incident_tickets/{ticket_id}"
        provider = "local_db"
        ticket_status = "persisted_local"

    error_basis = str(params.get("error_text") or "\n".join([safe_summary, *evidence_lines]))
    err_sig = normalize_error_signature(error_basis)

    initialize(path)
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            """INSERT INTO incident_tickets(
                   id, action_id, task_id, target, repo, title, body,
                   evidence_lines_json, error_signature, provider,
                   issue_number, issue_url, status, created_by, created_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                ticket_id,
                action["id"],
                action.get("task_id"),
                target,
                repo or None,
                safe_title,
                issue_body,
                json.dumps(evidence_lines, ensure_ascii=False),
                err_sig,
                provider,
                issue_number,
                issue_url,
                ticket_status,
                decided_by,
                now,
            ),
        )
        audit.record_db(db, decided_by, f"ticket.{provider}", f"{ticket_id}:{issue_url}")

    scope = "service" if target else "actor"
    scope_key = str(target) if target else decided_by
    evidence_hint = f" | 证据: {evidence_lines[0]}" if evidence_lines else ""
    saved_memory = long_term.remember(
        path,
        scope,
        scope_key,
        f"{safe_title} — {safe_summary}{evidence_hint}"[:500],
        kind="confirmed_root_cause",
        error_text=evidence_lines[0] if evidence_lines else error_basis,
        source_id=action.get("task_id") or ticket_id,
        confirmed_by=decided_by,
        now=now,
    )

    return {
        "ticket_id": ticket_id,
        "provider": provider,
        "status": ticket_status,
        "repo": repo or None,
        "target": target,
        "title": safe_title,
        "issue_number": issue_number,
        "issue_url": issue_url,
        "evidence_lines": evidence_lines,
        "memory_id": saved_memory["id"],
        "error_signature": saved_memory["error_signature"],
    }


def _default_execute(
    path: Path,
    action: dict,
    decided_by: str,
    *,
    now: float | None = None,
    http_transport: httpx.BaseTransport | None = None,
) -> dict:
    ts = time() if now is None else float(now)
    kind = action["action_type"]
    params = action["params"]
    if kind == "save_confirmed_memory":
        scope = params.get("scope", "service" if action["target"] else "actor")
        scope_key = params.get("scope_key") or action["target"] or decided_by
        summary = params.get("summary") or action["reason"]
        mem_kind = params.get("kind", "confirmed_root_cause")
        saved = long_term.remember(
            path,
            scope,
            scope_key,
            summary,
            kind=mem_kind,
            error_text=params.get("error_text"),
            source_id=action["task_id"] or action["id"],
            confirmed_by=decided_by,
            now=ts,
        )
        return {
            "memory_id": saved["id"],
            "scope": saved["scope"],
            "scope_key": saved["scope_key"],
            "error_signature": saved["error_signature"],
        }

    if kind == "create_ticket_draft":
        return _execute_create_ticket(
            path,
            action,
            decided_by,
            now=ts,
            http_transport=http_transport,
        )

    if kind == "rerun_probe":
        return _execute_rerun_probe(path, action, decided_by, now=ts)

    raise ValueError(f"No executor registered for {kind}")


def approve_and_execute(
    path: Path,
    action_id: str,
    decided_by: str,
    *,
    executor=None,
    now: float | None = None,
    http_transport: httpx.BaseTransport | None = None,
) -> dict | None:
    actor = decided_by.strip() if isinstance(decided_by, str) else ""
    if not actor:
        raise ValueError("decided_by must be non-empty")
    initialize(path)
    ts = time() if now is None else float(now)

    # Atomically claim the pending -> approved transition so concurrent approvals
    # can never execute the same action twice.
    with closing(connect(path)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM pending_actions WHERE id=?", (action_id,)).fetchone()
        if row is None:
            return None
        if row["state"] != "pending":
            raise ActionConflict(f"Action {action_id} is already {row['state']}.")
        db.execute(
            "UPDATE pending_actions SET state='approved', decided_by=?, decided_at=? WHERE id=? AND state='pending'",
            (actor, ts, action_id),
        )
        audit.record_db(db, actor, "action.approve", action_id)
        action = _format_row(row)

    try:
        if executor is not None:
            outcome = redact_data(executor(path, action, actor))
        else:
            outcome = redact_data(
                _default_execute(path, action, actor, now=ts, http_transport=http_transport)
            )
        final_state = "executed"
    except Exception as exc:
        outcome = {"error": redact(f"{type(exc).__name__}: {exc}")}
        final_state = "failed"

    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "UPDATE pending_actions SET state=?, result_json=? WHERE id=?",
            (final_state, json.dumps(outcome, ensure_ascii=False), action_id),
        )
        audit.record_db(db, actor, f"action.{final_state}", action_id)
    return get_action(path, action_id)
