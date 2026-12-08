import json
import os
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from guanwei.config import API_BASE, LOCAL_CREDENTIALS, MODEL_TIMEOUT
from guanwei.security.limits import before_model_call
from guanwei.security.redaction import redact_data

_prepaid_http_request = ContextVar("guanwei_prepaid_http_request", default=False)


def is_sdk_client(client):
    from openai import OpenAI
    return issubclass(type(client), OpenAI)


def _guard_http_request(request):
    """Cover direct use of the returned SDK, including direct SDK retry attempts."""
    if request.method == "POST" and request.url.path.rstrip("/").endswith("/responses"):
        if _prepaid_http_request.get():
            _prepaid_http_request.set(False)
        else:
            before_model_call(local_fallback=True)


def create_response(client, **options):
    """Dispatch one SDK attempt with the current actor or a local SDK budget."""
    real_sdk = is_sdk_client(client)
    if real_sdk and client.max_retries != 0:
        # Do not change the caller's client or close its shared HTTP connection pool.
        client = client.with_options(max_retries=0)
    charged = before_model_call(local_fallback=real_sdk)
    token = _prepaid_http_request.set(charged)
    try:
        return client.responses.create(**options)
    finally:
        _prepaid_http_request.reset(token)


def read_local_key(path: Path = LOCAL_CREDENTIALS) -> str | None:
    """Read the explicitly designated local file without printing its contents."""
    if not path.exists():
        return None
    if path.stat().st_size > 16_384:
        raise ValueError("本地凭证文件大小不符合预期。")
    config = json.loads(path.read_text(encoding="utf-8-sig"))
    if config.get("base_url", API_BASE).rstrip("/") != API_BASE:
        raise ValueError("本地凭证只能用于官方 API 地址。")
    key = config.get("api_key")
    if not isinstance(key, str) or not key.strip():
        raise ValueError("本地凭证文件缺少有效 Key。")
    return key.strip()

def call_model(client: Any, model: str, messages: list[dict[str, str]], max_tokens: int) -> dict:
    """Exactly one SDK call. This does not execute tools or provide Agent behavior."""
    started = time.perf_counter()
    messages = redact_data(messages)
    response = create_response(
        client,
        model=model,
        input=messages,
        max_output_tokens=max_tokens,
        reasoning={"effort": "low"},
        store=False,
    )
    usage = response.usage.model_dump(mode="json") if response.usage else None
    refusals = [part.refusal for item in response.output if item.type == "message"
                for part in item.content if part.type == "refusal"]
    return redact_data({
        "network_verified": True,
        "model": response.model,
        "request_id": getattr(response, "_request_id", None),
        "elapsed_seconds": round(time.perf_counter() - started, 3),
        "usage": usage,
        "status": response.status,
        "incomplete_details": response.incomplete_details.model_dump(mode="json") if response.incomplete_details else None,
        "answer": response.output_text,
        "refusal": refusals or None,
    })

def create_client():
    from openai import DefaultHttpxClient, OpenAI
    key = os.getenv("OPENAI_API_KEY") or read_local_key()
    if not key:
        raise ValueError("Missing API key")
    return OpenAI(api_key=key, base_url=API_BASE, timeout=MODEL_TIMEOUT, max_retries=0,
                  http_client=DefaultHttpxClient(event_hooks={"request": [_guard_http_request]}))
