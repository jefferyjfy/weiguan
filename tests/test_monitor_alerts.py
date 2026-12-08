import asyncio
import json
import os
import unittest
from unittest.mock import patch

import httpx

from guanwei.monitoring import alerts, feishu


class MonitorAlertTests(unittest.TestCase):
    webhook = "https://example.invalid/hook/test-secret"
    event = {
        "id": 13, "incident_id": 7, "target": "订单 API", "kind": "opened",
        "created_at": 0, "evidence": "HTTP 503\nconnection pool timeout",
    }

    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"GUANWEI_FEISHU_SIGNING_SECRET": ""}))

    def send_with(self, handler, event=None, monitor_url=None):
        with patch.object(feishu.httpx, "AsyncHTTPTransport", return_value=httpx.MockTransport(handler)):
            alerts.deliver(event or self.event, self.webhook, monitor_url)

    def test_local_events_show_times_ids_and_evidence(self):
        with self.assertLogs(alerts.logger, level="INFO") as log:
            alerts.deliver(self.event, None)
            alerts.deliver(dict(self.event, kind="reminder"), None)
            alerts.deliver(dict(self.event, kind="recovered"), None)
        self.assertEqual([r.levelname for r in log.records], ["WARNING", "WARNING", "INFO"])
        self.assertIn("故障告警", log.output[0])
        self.assertIn("订单 API", log.output[0])
        self.assertIn("未认领提醒", log.output[1])
        self.assertIn("请打开观微监测页认领并排查", log.output[1])
        self.assertIn("服务恢复", log.output[2])
        self.assertIn("1970-01-01 00:00:00 UTC", log.output[0])
        self.assertIn("事故 #7 | 通知 #13", log.output[0])
        self.assertIn("HTTP 503 connection pool timeout", log.output[0])

    def test_successful_current_and_legacy_responses(self):
        for result in ({"code": 0}, {"StatusCode": 0}, {"code": 0, "StatusCode": 0}):
            with self.subTest(result=result):
                def handler(request):
                    self.assertEqual(request.method, "POST")
                    self.assertEqual(str(request.url), self.webhook)
                    self.assertTrue(all(0 < t <= 5 for t in request.extensions["timeout"].values()))
                    data = json.loads(request.content)
                    self.assertEqual(data["msg_type"], "text")
                    self.assertNotIn("sign", data)
                    self.assertNotIn("timestamp", data)
                    text = data["content"]["text"]
                    self.assertLess(len(text), 1800)
                    self.assertNotIn(self.webhook, text)
                    self.assertNotIn("\x00", text)
                    return httpx.Response(200, json=result)
                event = dict(self.event, evidence=self.webhook + "\x00" + "x" * 8000)
                self.send_with(handler, event)

    def test_signed_text_and_card_use_a_fresh_feishu_signature_at_dispatch(self):
        with patch.dict(os.environ, {"GUANWEI_FEISHU_SIGNING_SECRET": "demo"}):
            for dashboard, kind in ((None, "text"), ("https://ops.invalid/monitor", "interactive")):
                with self.subTest(kind=kind):
                    seen = []

                    def handler(request):
                        payload = json.loads(request.content)
                        self.assertEqual(payload["msg_type"], kind)
                        self.assertNotIn("demo", str(payload))
                        seen.append((payload["timestamp"], payload["sign"]))
                        return httpx.Response(200, json={"code": 0})

                    with patch.object(feishu, "time", side_effect=(1599360473, 1599360474)):
                        for _ in range(2):
                            self.send_with(handler, dict(self.event, target="demo"), dashboard)
                    self.assertEqual(seen[0], ("1599360473", "l1N0gAcBjdwBvGm1xMjOF0XSyaLRpR7tuO5dHfhAYc8="))
                    self.assertEqual(seen[1][0], "1599360474")
                    self.assertNotEqual(seen[0][1], seen[1][1])

    def test_card_links_to_same_incident_and_sends_only_probe_summary(self):
        for kind, label in alerts.EVENT_NAMES.items():
            with self.subTest(kind=kind):
                dashboard = "https://ops.example.invalid/monitor"
                evidence = "HTTP 503（12 ms）。\n<at id=all></at> error customer=123 raw-internal-line"

                def handler(request):
                    payload = json.loads(request.content)
                    self.assertEqual(payload["msg_type"], "interactive")
                    self.assertNotIn(self.webhook, str(payload))
                    card = payload["card"]
                    title = card["header"]["title"]
                    self.assertEqual(title["tag"], "plain_text")
                    self.assertIn(label, title["content"])
                    content, action = card["elements"]
                    self.assertEqual(content["text"]["tag"], "plain_text")
                    self.assertIn("探测结果 HTTP 503", content["text"]["content"])
                    self.assertNotIn("123", str(payload))
                    self.assertNotIn("raw-internal-line", str(payload))
                    self.assertNotIn("<at", str(payload))
                    if kind == "reminder":
                        self.assertIn("事故 #7 尚无人认领", content["text"]["content"])
                    button, = action["actions"]
                    self.assertEqual(button, {
                        "tag": "button", "text": {"tag": "plain_text", "content": "查看故障"},
                        "type": "primary", "url": dashboard + "#incident-7",
                    })
                    return httpx.Response(200, json={"code": 0})

                event = dict(self.event, kind=kind, target=self.webhook, evidence=evidence)
                self.send_with(handler, event, dashboard)

    def test_webhook_cannot_be_echoed_as_dashboard_button(self):
        def handler(request):
            data = json.loads(request.content)
            self.assertEqual(data["msg_type"], "text")
            text = data["content"]["text"]
            self.assertIn("健康检查异常", text)
            self.assertNotIn("test-secret", text)
            self.assertNotIn("private-origin", text)
            return httpx.Response(200, json={"code": 0})

        event = dict(self.event, evidence="private-origin " + "x" * 1590 + self.webhook)
        self.send_with(handler, event, monitor_url=self.webhook)

    def test_delivery_failure_is_retryable_and_does_not_expose_secrets(self):
        for status, body in (
            (302, b""), (429, b""), (200, b"{}"), (200, b'{"code":false}'),
            (200, b"[]"), (200, b"bad JSON"), (200, b"*" * 8193),
            (200, b'{"code":0,"StatusCode":1}'), (200, b'{"code":19024}'),
        ):
            with self.subTest(status=status, body=body[:30]):
                seen = []

                def handler(request):
                    seen.append(request)
                    return httpx.Response(status, content=body, headers={"Location": self.webhook})

                with self.assertRaises(alerts.DeliveryError) as caught:
                    self.send_with(handler)
                self.assertEqual(len(seen), 1)
                self.assertNotIn(self.webhook, str(caught.exception))

        def timeout(request):
            raise httpx.ReadTimeout(f"timed out at {request.url!s}", request=request)

        with self.assertRaises(alerts.DeliveryError) as caught:
            self.send_with(timeout)
        self.assertNotIn(self.webhook, str(caught.exception))

    def test_total_deadline_cancels_a_trickling_response(self):
        class Trickle(httpx.AsyncByteStream):
            async def __aiter__(self):
                while True:
                    await asyncio.sleep(0.005)
                    yield b" "

        with patch.object(feishu, "DELIVERY_TIMEOUT", 0.04):
            with self.assertRaises(alerts.DeliveryError):
                self.send_with(lambda request: httpx.Response(200, stream=Trickle()))
