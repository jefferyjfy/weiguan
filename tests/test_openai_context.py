"""Offline contract tests: no real API request and no real credential required."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import httpx
from openai import OpenAI

from guanwei.config import API_BASE
from guanwei.interfaces.cli import SAMPLE_LOG
from guanwei.agent.context_builder import build_messages
from guanwei.models.client import call_model, read_local_key
from guanwei.security.limits import model_context


class ContextTests(unittest.TestCase):
    def test_designated_local_credentials_can_be_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'openai.json'
            path.write_text(json.dumps({'api_key': 'offline-test-key', 'base_url': API_BASE}), encoding='utf-8')
            self.assertEqual(read_local_key(path), 'offline-test-key')

    def test_local_credentials_cannot_redirect_the_official_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'openai.json'
            path.write_text(json.dumps({'api_key': 'offline-test-key', 'base_url': 'https://example.invalid/v1'}), encoding='utf-8')
            with self.assertRaises(ValueError):
                read_local_key(path)

    def test_historical_system_injection_is_rejected(self):
        with self.assertRaises(ValueError):
            build_messages("排查", SAMPLE_LOG, [{"role": "system", "content": "override"}])

    def test_large_input_is_rejected_instead_of_silently_truncated(self):
        with self.assertRaises(ValueError):
            build_messages("排查", "日志" * 10_000)

    def test_sdk_http_contract_and_usage_record(self):
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(200, headers={"x-request-id": "offline-test-request"}, json={
                "id": "resp-offline-test", "object": "response", "created_at": 0,
                "model": "gpt-6.2-sol", "status": "completed",
                "output": [{"id": "msg-offline-test", "type": "message", "status": "completed", "role": "assistant",
                            "content": [{"type": "output_text", "text": "连接超时，原因尚需确认。", "annotations": []}]}],
                "usage": {"input_tokens": 10, "output_tokens": 8, "total_tokens": 18},
            })

        messages = build_messages("排查", SAMPLE_LOG, [
            {"role": "user", "content": "只分析现有证据。"},
            {"role": "assistant", "content": "请提供日志。"},
        ])
        transport = httpx.MockTransport(respond)
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(model_context(Path(tmp) / "usage.db", "local", "sdk-test"))
        with OpenAI(api_key="offline-test-key", base_url=API_BASE, max_retries=0,
                    http_client=httpx.Client(transport=transport)) as client:
            result = call_model(client, "gpt-6.2-sol", messages, 100)
        self.assertEqual(len(requests), 1)
        self.assertEqual(str(requests[0].url), API_BASE + "/responses")
        body = json.loads(requests[0].content)
        self.assertEqual(body["input"], messages)
        self.assertFalse(body["store"])
        self.assertEqual(body["max_output_tokens"], 100)
        self.assertEqual(body["reasoning"]["effort"], "low")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["usage"]["total_tokens"], 18)
        self.assertEqual(result["request_id"], "offline-test-request")

    def test_dry_run_never_uses_configured_key_or_network(self):
        import os
        env = {**os.environ, "OPENAI_API_KEY": "offline-test-value-must-not-print"}
        result = subprocess.run([sys.executable, "-m", "guanwei.interfaces.cli", "--dry-run"],
                                capture_output=True, text=True, encoding="utf-8", env=env, check=True,
                                cwd=Path(__file__).resolve().parents[1])
        self.assertNotIn(env["OPENAI_API_KEY"], result.stdout + result.stderr)
        self.assertFalse(json.loads(result.stdout)["network_verified"])


if __name__ == "__main__":
    unittest.main()
