import unicodedata
from pathlib import Path
from time import time
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path as PathParam, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from guanwei.monitoring import store
from guanwei.security import audit
from guanwei.security.redaction import redact

router = APIRouter(prefix="/monitor")
IncidentId = Annotated[int, PathParam(ge=1, le=2**63 - 1)]


class Acknowledgement(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    owner: str | None = Field(default=None, min_length=1, max_length=80)

    @field_validator("owner", mode="before")
    @classmethod
    def clean_owner(cls, value):
        if isinstance(value, str):
            if any(unicodedata.category(ch) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for ch in value):
                raise HTTPException(422, "认领人姓名含不可显示的字符或换行符。")
            return value.strip()
        return value


def check_write_origin(request: Request):
    origin = request.headers.get("origin")
    foreign_origin = origin is not None and origin != f"{request.url.scheme}://{request.url.netloc}"
    if foreign_origin or request.headers.get("sec-fetch-site") == "cross-site":
        raise HTTPException(403, "请从观微监控页提交认领。")
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(415, "请使用 application/json 提交认领。")


@router.get("", include_in_schema=False)
def monitor_page():
    return FileResponse(Path(__file__).with_name("monitor.html"))


@router.get("/status")
def monitor_status(request: Request):
    state = request.app.state
    config = state.monitor_config
    tasks = state.monitor_tasks
    principal = request.state.principal
    scope = None if "*" in principal.view_targets else principal.view_targets
    history = store.snapshot(state.monitor_db, targets=scope)
    for rows in history.values():
        for row in rows:
            _redact_row(row)
    configured = [t.name for t in config.targets if principal.can_view(t.name)] if config else []
    visible_names = set(configured) | {row["target"] for row in history["targets"]}
    return {
        "enabled": config is not None,
        "running": bool(tasks) and all(not task.done() for task in tasks),
        "configured_targets": configured,
        "identity": {"subject": principal.subject, "local": principal.local, "knowledge": principal.knowledge},
        "claim_targets": sorted(name for name in visible_names if principal.can_claim(name)),
        "channel": "飞书" if config and config.notification_channel == "feishu" else "本机日志",
        "live_diagnosis": bool(config and config.live_diagnosis),
        **history,
    }


def _redact_row(row):
    for key in ("evidence", "recovery_evidence", "acknowledged_by"):
        if row.get(key):
            row[key] = redact(row[key])
    return row


def _visible_incident(request, incident_id):
    incident = store.get_incident(request.app.state.monitor_db, incident_id)
    if incident is None or not request.state.principal.can_view(incident["target"]):
        raise HTTPException(404, "未找到该故障。")
    return _redact_row(incident)


@router.get("/incidents/{incident_id}")
def get_incident(incident_id: IncidentId, request: Request):
    incident = _visible_incident(request, incident_id)
    audit.record(request.app.state.monitor_db, request.state.principal.subject, "incident.read", str(incident_id))
    return incident


def check_claim_permission(incident_id: IncidentId, request: Request):
    incident = _visible_incident(request, incident_id)
    if not request.state.principal.can_claim(incident["target"]):
        raise HTTPException(403, "你只有此目标的查看权限。")


@router.post("/incidents/{incident_id}/ack", dependencies=[Depends(check_write_origin), Depends(check_claim_permission)])
def acknowledge(incident_id: IncidentId, body: Acknowledgement, request: Request):
    principal = request.state.principal
    if principal.local:
        if not body.owner:
            raise HTTPException(422, "请填写本机认领人姓名。")
        owner = body.owner
    else:
        if body.model_fields_set:
            raise HTTPException(422, "认领人由登录身份确定，请提交空 JSON 对象。")
        owner = principal.subject
    try:
        incident = store.acknowledge(request.app.state.monitor_db, incident_id, owner, time(), actor=principal.subject)
    except store.AckConflict as exc:
        raise HTTPException(409, redact(str(exc))) from exc
    if incident is None:
        raise HTTPException(404, "未找到该故障。")
    return _redact_row(incident)
