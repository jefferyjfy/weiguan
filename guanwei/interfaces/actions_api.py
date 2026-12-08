"""Minimal-intrusion FastAPI routes for HITL action approvals and long-term memories."""
from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from guanwei.agent import actions
from guanwei.interfaces.monitor_api import check_write_origin
from guanwei.memory import long_term
from guanwei.security.access import current_principal

router = APIRouter()


class ActionProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action_type: Literal["rerun_probe", "save_confirmed_memory", "create_ticket_draft"]
    params: dict[str, Any] = Field(default_factory=dict)
    reason: str = Field(min_length=1, max_length=500)
    task_id: str | None = Field(default=None, max_length=128)
    target: str | None = Field(default=None, max_length=100)


class MemoryCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    scope: Literal["service", "actor"]
    scope_key: str = Field(min_length=1, max_length=100)
    kind: Literal["confirmed_root_cause", "operator_preference"] = "confirmed_root_cause"
    summary: str = Field(min_length=1, max_length=500)
    source_id: str | None = Field(default=None, max_length=128)


def _db_path(request: Request):
    return request.app.state.monitor_db


@router.get("/actions")
def get_actions(request: Request, state: str | None = None, limit: int = 50):
    principal = current_principal()
    scope = None if "*" in principal.view_targets else principal.view_targets
    try:
        items = actions.list_actions(_db_path(request), state=state, targets=scope, limit=limit)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"actions": items}


@router.post("/actions", status_code=201, dependencies=[Depends(check_write_origin)])
def create_action(body: ActionProposal, request: Request):
    principal = current_principal()
    if body.target and not principal.can_claim(body.target):
        raise HTTPException(403, "你没有该目标的操作权限。")
    try:
        return actions.propose(
            _db_path(request),
            body.action_type,
            body.params,
            body.reason,
            task_id=body.task_id,
            target=body.target,
            proposed_by=principal.subject,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


def _authorized_action(request: Request, action_id: str) -> dict:
    principal = current_principal()
    action = actions.get_action(_db_path(request), action_id)
    if action is None:
        raise HTTPException(404, "未找到该待审批动作。")
    if action["target"]:
        if not principal.can_view(action["target"]):
            raise HTTPException(404, "未找到该待审批动作。")
        if not principal.can_claim(action["target"]):
            raise HTTPException(403, "你只有此目标的查看权限。")
    return action


@router.post("/actions/{action_id}/approve", dependencies=[Depends(check_write_origin)])
def approve_action(action_id: str, request: Request):
    _authorized_action(request, action_id)
    principal = current_principal()
    try:
        result = actions.approve_and_execute(_db_path(request), action_id, principal.subject)
    except actions.ActionConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    if result is None:
        raise HTTPException(404, "未找到该待审批动作。")
    return result


@router.post("/actions/{action_id}/reject", dependencies=[Depends(check_write_origin)])
def reject_action(action_id: str, request: Request):
    _authorized_action(request, action_id)
    principal = current_principal()
    try:
        result = actions.reject(_db_path(request), action_id, principal.subject)
    except actions.ActionConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    if result is None:
        raise HTTPException(404, "未找到该待审批动作。")
    return result


@router.get("/memories")
def get_memories(request: Request, service: str | None = None, limit: int = 10):
    principal = current_principal()
    if service and not principal.can_view(service):
        raise HTTPException(403, "你没有查看该服务历史记忆的权限。")
    items = long_term.recall(
        _db_path(request),
        service=service,
        actor=None if service else principal.subject,
        limit=max(1, min(limit, 50)),
    )
    return {"memories": items}


@router.post("/memories", status_code=201, dependencies=[Depends(check_write_origin)])
def create_memory(body: MemoryCreate, request: Request):
    principal = current_principal()
    if body.scope == "service" and not principal.can_claim(body.scope_key):
        raise HTTPException(403, "你没有写入该服务历史记忆的权限。")
    if body.scope == "actor" and not principal.local and body.scope_key != principal.subject:
        raise HTTPException(403, "只能写入当前登录身份的偏好记忆。")
    try:
        return long_term.remember(
            _db_path(request),
            body.scope,
            body.scope_key,
            body.summary,
            kind=body.kind,
            source_id=body.source_id,
            confirmed_by=principal.subject,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
