"""Read-only HTTP checks and bounded local evidence for a configured target."""

import asyncio
import logging
import math
import os
import re
import socket
import ssl
import stat
from time import monotonic
from urllib.parse import urlsplit

import httpx

from guanwei.retrieval import runbooks
from guanwei.security.redaction import redact_monitor


_TAIL_BYTES = 16 * 1024
_ERROR = re.compile(
    r"error|exception|fail(?:ed|ure)?|fatal|critical|traceback|time[ -]?out|timed out|"
    r"refused|exhausted|unavailable|out of memory|错误|异常|失败|超时|耗尽|拒绝", re.I
)
_CONTROL = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|[\x00-\x1f\x7f]")
_TLS_CONTEXT = ssl.create_default_context()


def _log_evidence(path):
    # Avoid blocking on a FIFO and reject devices or streams, even after a rotation.
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        with os.fdopen(os.open(path, flags), "rb", buffering=0) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                return "应用日志不可读（需要普通文件）。", []
            start = max(0, info.st_size - _TAIL_BYTES)
            stream.seek(start)
            data = stream.read(_TAIL_BYTES)
    except (OSError, ValueError):
        return "应用日志暂不可读。", []
    if start:
        # Discard a possible partial first line whose credential label may be cut off.
        data = data.partition(b"\n")[2]

    # Remove escape sequences before matching credentials, but preserve newlines
    # until the sanitizer has processed any multi-line private-key blocks.
    lines = [_CONTROL.sub(" ", line) for line in data.decode("utf-8", errors="replace").splitlines()]
    excerpts = []
    for line in reversed(redact_monitor("\n".join(lines)).splitlines()):
        if not _ERROR.search(line):
            continue
        excerpts.append(line.strip()[:240])
        if len(excerpts) == 3:
            break
    if not excerpts:
        return "近期应用日志未找到错误线索。", []
    return "近期应用日志线索（需核对时间与因果）", excerpts[::-1]


def _network_error(exc):
    # httpx and httpcore wrap OS errors. Dual-stack connection attempts may
    # produce an ExceptionGroup containing one cause for each attempted address.
    causes = [exc]
    seen = set()
    while causes:
        current = causes.pop()
        if current in seen:
            continue
        seen.add(current)
        if isinstance(current, socket.gaierror):
            return "DNS 解析失败，检查服务名和解析器。", "DNS"
        if isinstance(current, ssl.SSLError):
            return "TLS 握手或证书校验失败，检查证书和服务端 HTTPS 配置。", "TLS"
        if isinstance(current, TimeoutError):
            return "健康检查超时，连接或响应未在期限内完成。", "timeout"
        if isinstance(current, ConnectionRefusedError):
            return "TCP 连接被拒绝，检查服务进程和监听端口。", "TCP refused"
        if isinstance(current, BaseExceptionGroup):
            causes.extend(current.exceptions)
        cause = current.__cause__ or current.__context__
        if cause is not None:
            causes.append(cause)
    return "连接失败或被中断，检查网络连通性和服务进程。", "TCP error"


async def _request(url, timeout):
    try:
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None:
            return False, "健康检查地址配置有误。", "Invalid URL"
        started = monotonic()
        async with asyncio.timeout(timeout):
            # Using the transport directly avoids proxy lookup, redirects, and
            # request-URL INFO logs. Closing the stream skips the response body.
            async with httpx.AsyncHTTPTransport(verify=_TLS_CONTEXT, trust_env=False) as transport:
                reply = await transport.handle_async_request(httpx.Request("GET", url))
                status = reply.status_code
                await reply.aclose()
        elapsed_ms = round((monotonic() - started) * 1000)
    except (TimeoutError, httpx.TimeoutException):
        return False, "健康检查超时，连接或响应未在期限内完成。", "timeout"
    except (httpx.NetworkError, OSError) as exc:
        note, signal = _network_error(exc)
        return False, note, signal
    except httpx.ProtocolError:
        return False, "未收到有效的 HTTP 响应，检查协议和服务端日志。", "Invalid HTTP response"
    except (ValueError, httpx.InvalidURL):
        return False, "健康检查地址配置有误。", "Invalid URL"

    observation = f"HTTP {status}（{elapsed_ms} ms）。"
    if 200 <= status < 300:
        return True, observation, str(status)
    if 300 <= status < 400:
        hint = "健康端点返回重定向，检查探针路径。"
    elif status in (401, 403):
        hint = "健康端点拒绝访问，检查访问策略。"
    elif 400 <= status < 500:
        hint = "检查健康端点的路径和请求要求。"
    else:
        hint = "检查服务端、网关及依赖日志以确认原因。"
    return False, observation + hint, str(status)


def _failure_evidence(evidence, signal, log_file):
    excerpts = []
    if log_file is not None:
        note, excerpts = _log_evidence(log_file)
        evidence = "\n".join([evidence, note, *excerpts])
    try:
        cards = runbooks.retrieve("\n".join([signal, *excerpts]), hybrid=False)
        evidence += "".join(f"\n建议核查 [{card['id']}] {card['guidance']}" for card in cards)
    except Exception as exc:
        logging.getLogger(__name__).warning("手册检索失败（%s）。", type(exc).__name__)
    return evidence


async def probe_async(target) -> tuple[bool, str]:
    """Start a fresh, cancellable GET and enrich failures with local evidence."""
    if not math.isfinite(target.timeout) or target.timeout <= 0:
        raise ValueError("健康检查超时必须是有限的正数。")
    healthy, evidence, signal = await _request(target.url, target.timeout)
    if not healthy:
        evidence = await asyncio.to_thread(_failure_evidence, evidence, signal, target.log_file)
    return healthy, evidence
