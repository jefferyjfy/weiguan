"""Authenticate gateway assertions and scope each HTTP request to its operator."""
import hmac
import ipaddress
import json
import os
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse


@dataclass(frozen=True)
class Principal:
    subject: str
    view_targets: frozenset[str]
    claim_targets: frozenset[str]
    knowledge: bool
    local: bool = False

    def can_view(self, target):
        return "*" in self.view_targets or target in self.view_targets

    def can_claim(self, target):
        return "*" in self.claim_targets or target in self.claim_targets


_LOCAL = Principal("local", frozenset({"*"}), frozenset({"*"}), True, local=True)
_principal = ContextVar("guanwei_principal", default=_LOCAL)


def current_principal() -> Principal:
    return _principal.get()


@dataclass(frozen=True)
class AccessPolicy:
    users: dict[str, Principal] | None = None
    token: bytes | None = field(default=None, repr=False)


class _Grants(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    view: list[str] = Field(default_factory=list)
    claim: list[str] = Field(default_factory=list)
    knowledge: bool = False


class _Config(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    users: dict[str, _Grants]


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate key")
        result[key] = value
    return result


def load_access() -> AccessPolicy:
    filename = os.environ.get("GUANWEI_ACCESS_CONFIG")
    token = os.environ.get("GUANWEI_PROXY_TOKEN")
    if filename is None and token is None:
        return AccessPolicy()
    if not filename:
        raise ValueError("请设置 GUANWEI_ACCESS_CONFIG 指向权限配置文件。")
    if not token or len(token) < 32 or not all("!" <= c <= "~" for c in token):
        raise ValueError("GUANWEI_PROXY_TOKEN 需要至少 32 个可见 ASCII 字符。")
    try:
        raw = json.loads(Path(filename).read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_keys)
        config = _Config.model_validate(raw)
        users = {}
        for subject, grants in config.users.items():
            if (not 1 <= len(subject) <= 80 or subject == "local" or subject.startswith(("system:", "monitor:"))
                    or not all("!" <= c <= "~" and c != "," for c in subject)):
                raise ValueError("Invalid gateway subject")
            for targets in (grants.view, grants.claim):
                if (len(targets) != len(set(targets)) or any(not t or t.strip() != t or not t.isprintable()
                                                              or len(t) > 100 for t in targets)):
                    raise ValueError("Invalid target grant")
            users[subject] = Principal(subject, frozenset(grants.view + grants.claim),
                                       frozenset(grants.claim), grants.knowledge)
    except (OSError, ValueError, RecursionError):
        raise ValueError("无法加载权限配置，请核对用户、目标、字段类型和重复项。") from None
    return AccessPolicy(users, token.encode("ascii"))


def _loopback_ip(host):
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _local_host(authority):
    if not authority or any(c in authority for c in "/\\@?#%,") or not authority.isascii():
        return False
    if any(c.isspace() or not c.isprintable() for c in authority):
        return False
    try:
        parsed = urlsplit("//" + authority)
        if parsed.port == 0 or authority.endswith(":"):
            return False
        host = parsed.hostname
        # Require the entire authority to match. urlsplit also accepts text after ']'.
        literal = f"[{host}]" if host and ":" in host else host
        expected = f"{literal}:{parsed.port}" if parsed.port is not None else literal
        return authority.lower() == expected and (host == "localhost" or _loopback_ip(host))
    except ValueError:
        return False


def _authenticate(scope, headers, host, policy):
    if policy.users is None:
        peer = scope.get("client")
        forwarded = any(name.startswith("x-forwarded-") or name in
                        {"forwarded", "via", "x-real-ip", "x-guanwei-proxy-token"} for name in headers)
        if not peer or not _loopback_ip(peer[0]) or not _local_host(host) or forwarded:
            return None, 403
        return _LOCAL, None
    tokens = headers.getlist("x-guanwei-proxy-token")
    subjects = headers.getlist("x-forwarded-user")
    if (len(tokens) != 1 or len(subjects) != 1
            or not hmac.compare_digest(tokens[0].encode("latin-1"), policy.token)):
        return None, 401
    principal = policy.users.get(subjects[0])
    return (principal, None) if principal is not None else (None, 403)


class AccessMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in {"http", "websocket"}:
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        hosts = headers.getlist("host")
        policy = getattr(scope["app"].state, "access_policy", None)
        principal = None
        if policy is None:
            denied = 503
        elif len(hosts) != 1:
            denied = 400
        else:
            principal, denied = _authenticate(scope, headers, hosts[0], policy)
        if principal is not None:
            path = scope["path"]
            root = scope.get("root_path", "").rstrip("/")
            if root and path.startswith(root + "/"):
                path = path[len(root):]
            if (path == "/knowledge" or path.startswith("/knowledge/")) and not principal.knowledge:
                denied = 403
            if scope.get("method") not in {"GET", "HEAD", "OPTIONS"}:
                scheme = {"ws": "http", "wss": "https"}.get(scope["scheme"], scope["scheme"])
                origins = headers.getlist("origin")
                if ((origins and origins != [f"{scheme}://{hosts[0]}"])
                        or "cross-site" in headers.getlist("sec-fetch-site")):
                    denied = 403
        if denied is not None:
            if scope["type"] == "websocket":
                return await send({"type": "websocket.close", "code": 1008})
            reason = {400: "无效的请求主机。", 401: "请通过企业登录网关访问。", 403: "无权访问。",
                      503: "访问策略尚未加载。"}[denied]
            response = JSONResponse({"detail": reason}, status_code=denied,
                                    headers={"X-Guanwei-Service": "guanwei", "Cache-Control": "no-store"})
            return await response(scope, receive, send)
        scope.setdefault("state", {})["principal"] = principal
        context = _principal.set(principal)

        async def private_response(message):
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        try:
            await self.app(scope, receive, private_response)
        finally:
            _principal.reset(context)
