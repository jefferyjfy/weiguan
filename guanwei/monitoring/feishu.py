"""Send a text notification or a dashboard link card to a Feishu webhook."""
import asyncio
import base64
import hmac
import json
import os
from time import time

import httpx


DELIVERY_TIMEOUT = 5.0


class DeliveryError(RuntimeError):
    """A failed delivery may be retried using the same event ID."""


def send(webhook_url: str, title: str, body: str, incident_url: str | None) -> None:
    secret = os.getenv("GUANWEI_FEISHU_SIGNING_SECRET")
    if secret:
        title = title.replace(secret, "***")
        body = body.replace(secret, "***")
        if incident_url and secret in incident_url:
            incident_url = None
    if incident_url:
        payload = {
            "msg_type": "interactive",
            "card": {
                "header": {"title": {"tag": "plain_text", "content": title}},
                "elements": [
                    {"tag": "div", "text": {"tag": "plain_text", "content": body}},
                    {"tag": "action", "actions": [{
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "查看故障"},
                        "type": "primary",
                        "url": incident_url,
                    }]},
                ],
            },
        }
    else:
        payload = {"msg_type": "text", "content": {"text": f"{title}\n{body}"}}
    if secret:
        # Feishu signs an empty message, using the Unix timestamp, LF and bot
        # secret as its HMAC key. Sign at dispatch so a retried event stays valid.
        timestamp = str(int(time()))
        key = f"{timestamp}\n{secret}".encode("utf-8")
        payload["timestamp"] = timestamp
        payload["sign"] = base64.b64encode(hmac.digest(key, b"", "sha256")).decode("ascii")
    asyncio.run(_post(webhook_url, payload))


async def _post(webhook_url, payload):
    # The high-level HTTP client logs full request URLs at INFO. A webhook path
    # contains the bot credential, so send a single request via the transport.
    try:
        request = httpx.Request("POST", webhook_url, json=payload,
                                extensions={"timeout": httpx.Timeout(DELIVERY_TIMEOUT).as_dict()})
        async with asyncio.timeout(DELIVERY_TIMEOUT), httpx.AsyncHTTPTransport() as transport:
            response = await transport.handle_async_request(request)
            try:
                if not response.is_success:
                    raise DeliveryError(f"飞书返回 HTTP {response.status_code}")
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > 8192:
                        raise DeliveryError("飞书响应超出大小限制")
                    body.extend(chunk)
            finally:
                await response.aclose()
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError):
        raise DeliveryError("飞书请求失败，请检查网络和机器人配置") from None

    try:
        result = json.loads(body)
    except (ValueError, RecursionError):
        raise DeliveryError("飞书响应格式异常") from None
    if not isinstance(result, dict):
        raise DeliveryError("飞书响应格式异常")
    codes = [result[key] for key in ("code", "StatusCode") if key in result]
    if not codes or any(type(code) is not int for code in codes):
        raise DeliveryError("飞书响应缺少有效状态码")
    if any(code != 0 for code in codes):
        raise DeliveryError("飞书机器人拒绝了告警")
