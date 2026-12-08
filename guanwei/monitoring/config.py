"""Read monitoring targets only from the operator's local configuration."""
import os
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator


def _check_url(value, schemes):
    parts = urlsplit(value)
    if (parts.scheme not in schemes or not parts.hostname or parts.username is not None
            or parts.fragment or parts.port == 0 or any(c.isspace() or not c.isprintable() for c in value)):
        raise ValueError("Invalid endpoint URL")
    return value


class Target(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=100)
    url: str = Field(min_length=1, max_length=2048)
    timeout: float = Field(default=5, gt=0, le=30, allow_inf_nan=False)
    log_file: Path | None = None

    @field_validator("url")
    @classmethod
    def check_url(cls, value):
        return _check_url(value, {"http", "https"})

    @field_validator("name")
    @classmethod
    def check_name(cls, value):
        if not value.strip() or not value.isprintable():
            raise ValueError("Invalid target name")
        return value.strip()


class MonitorConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    targets: list[Target] = Field(min_length=1, max_length=32)
    interval_seconds: int = Field(default=30, ge=1, le=86400, strict=True)
    failure_threshold: int = Field(default=3, ge=1, le=100, strict=True)
    recovery_threshold: int = Field(default=2, ge=1, le=100, strict=True)
    reminder_after_seconds: int = Field(default=300, ge=0, le=604800, strict=True)
    monitor_url: str | None = Field(default=None, max_length=2048)
    live_diagnosis: bool = Field(default=False, strict=True)
    notification_channel: Literal["log", "feishu"] = "log"

    @field_validator("targets")
    @classmethod
    def unique_names(cls, targets):
        if len({target.name for target in targets}) != len(targets):
            raise ValueError("Each monitored target needs a unique name")
        return targets

    @field_validator("monitor_url")
    @classmethod
    def dashboard_url(cls, value):
        if value is None:
            return None
        _check_url(value, {"https", "http"})
        parts = urlsplit(value)
        if any(ch in value for ch in "?#\\") or not parts.path.rstrip("/").endswith("/monitor"):
            raise ValueError("Expected a monitor page URL without a query string")
        return value.rstrip("/")


def load_config():
    filename = os.getenv("GUANWEI_MONITOR_CONFIG")
    if not filename:
        return None, None
    path = Path(filename)
    try:
        config = MonitorConfig.model_validate_json(path.read_text(encoding="utf-8-sig"))
    except ValidationError as exc:
        issue = exc.errors(include_input=False, include_url=False)[0]
        field = ".".join(map(str, issue["loc"])) or "JSON"
        raise ValueError(f"监控配置无效（{field}），请检查字段、格式及取值范围。") from None
    except (OSError, UnicodeError):
        raise ValueError("无法读取 GUANWEI_MONITOR_CONFIG 指定的 UTF-8 文件。") from None
    for target in config.targets:
        if target.log_file is not None:
            target.log_file = (path.parent / target.log_file).resolve()
    webhook = None
    if config.notification_channel == "feishu":
        webhook = os.getenv("GUANWEI_FEISHU_WEBHOOK_URL", "")
        try:
            _check_url(webhook, {"https"})
        except ValueError:
            raise ValueError("使用飞书渠道时，请设置有效的 HTTPS 环境变量 GUANWEI_FEISHU_WEBHOOK_URL。") from None
    return config, webhook
