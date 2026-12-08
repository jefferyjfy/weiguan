"""Format a persisted monitoring event and deliver it to the configured channel."""
from datetime import datetime, timezone
import logging
import re

from guanwei.monitoring import feishu
from guanwei.monitoring.feishu import DeliveryError
from guanwei.security.redaction import redact_monitor


logger = logging.getLogger("uvicorn.error.monitoring")
EVENT_NAMES = {"opened": "故障告警", "reminder": "未认领提醒", "recovered": "服务恢复"}


def _field(value, limit, webhook_url):
    text = str(value)
    if webhook_url:
        text = text.replace(webhook_url, "[已隐藏]")
    text = redact_monitor(text)
    clean = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    return clean if len(clean) <= limit else clean[:limit - 1] + "…"


def _probe_summary(kind, evidence):
    # Only the numeric probe status may leave the evidence string. Everything
    # after the status (including arbitrary application log text) stays local.
    status = re.match(r"HTTP ([1-5][0-9]{2})\b", evidence[:10], re.ASCII)
    if status:
        return f"探测结果 HTTP {status[1]}"
    return "健康检查已恢复" if kind == "recovered" else "健康检查异常"


def deliver(event: dict, webhook_url: str | None, monitor_url: str | None = None) -> None:
    kind = event["kind"]
    target = _field(event["target"], 120, webhook_url)
    evidence = _probe_summary(kind, event["evidence"]) if webhook_url else _field(event["evidence"], 1600, None)
    when = datetime.fromtimestamp(event["created_at"], timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    incident_id = int(event["incident_id"])
    title = f"观微 · {EVENT_NAMES[kind]} | {target}"
    body = f"{when} | 事故 #{incident_id} | 通知 #{int(event['id'])}\n{evidence}"
    if kind == "reminder":
        body += f"\n事故 #{incident_id} 尚无人认领，请打开观微监测页认领并排查。"
    if webhook_url:
        # The dashboard URL is validated in monitor config. A pasted bot URL
        # must never become a clickable credential in the message.
        incident_url = None
        if monitor_url and webhook_url not in monitor_url:
            incident_url = f"{monitor_url}#incident-{incident_id}"
        feishu.send(webhook_url, title, body, incident_url)
    else:
        level = logging.INFO if kind == "recovered" else logging.WARNING
        logger.log(level, "%s\n%s", title, body)
