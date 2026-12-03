import json
import os
import time
from pathlib import Path
from typing import Any

from guanwei.config import API_BASE, LOCAL_CREDENTIALS, MODEL_TIMEOUT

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
    response = client.responses.create(
        model=model,
        input=messages,
        max_output_tokens=max_tokens,
        reasoning={"effort": "low"},
        store=False,
    )
    usage = response.usage.model_dump(mode="json") if response.usage else None
    refusals = [part.refusal for item in response.output if item.type == "message"
                for part in item.content if part.type == "refusal"]
    return {
        "network_verified": True,
        "model": response.model,
        "request_id": getattr(response, "_request_id", None),
        "elapsed_seconds": round(time.perf_counter() - started, 3),
        "usage": usage,
        "status": response.status,
        "incomplete_details": response.incomplete_details.model_dump(mode="json") if response.incomplete_details else None,
        "answer": response.output_text,
        "refusal": refusals or None,
    }

def create_client():
    from openai import OpenAI
    key = os.getenv("OPENAI_API_KEY") or read_local_key()
    if not key:
        raise ValueError("Missing API key")
    return OpenAI(api_key=key, base_url=API_BASE, timeout=MODEL_TIMEOUT, max_retries=0)
