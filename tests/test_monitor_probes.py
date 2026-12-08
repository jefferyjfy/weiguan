import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from time import monotonic
from types import SimpleNamespace
import socket
import ssl

import httpx
import pytest

from guanwei.monitoring import probes


@pytest.fixture
def endpoint():
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?", 1)[0]
            seen.append(path)
            status = {"ok": 204, "redirect": 302, "error": 503, "missing": 404, "internal": 500}[path[1:]]
            self.send_response(status)
            if status == 302:
                self.send_header("Location", "/ok")
            self.send_header("X-Private", "response-header-secret")
            self.end_headers()
            if status == 503:
                self.wfile.write(b"response-body-secret")

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", seen
        finally:
            server.shutdown()
            thread.join()


def target(url, log_file=None, timeout=2):
    return SimpleNamespace(name="checkout", url=url, log_file=log_file, timeout=timeout)


def probe(monitored):
    return asyncio.run(probes.probe_async(monitored))


def test_health_checks_do_not_follow_redirect_or_forward_secrets(endpoint, monkeypatch):
    base, seen = endpoint
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    assert probe(target(base + "/ok"))[0]
    healthy, note = probe(target(base + "/redirect?token=private-value"))
    assert not healthy
    assert "HTTP 302" in note and "重定向" in note
    assert "private-value" not in note and "response-header-secret" not in note
    assert seen == ["/ok", "/redirect"]


def test_log_tail_is_bounded_and_does_not_publish_common_secrets(endpoint, tmp_path):
    base, _ = endpoint
    logfile = tmp_path / "checkout.log"
    logfile.write_text(
        "ERROR stale-old-line\n" + "x" * 20000 + "\n"
        "INFO unrelated\n"
        "ERROR cannot reach postgres://admin:hiddenDsn@db:5432/orders\n"
        "ERROR upstream /pay?debug=hiddenQuery authorization: Bearer hiddenBearer\n"
        'ERROR pool exhausted {"api_key":"hiddenApiKey"}\n',
        encoding="utf-8",
    )
    healthy, note = probe(target(base + "/error?token=request-secret", logfile))
    assert not healthy and "HTTP 503" in note and "pool exhausted" in note
    assert "建议核查 [DB-01]" in note and "连接池占用和等待数" in note
    assert "stale-old-line" not in note and "INFO unrelated" not in note
    assert all(secret not in note for secret in (
        "response-body-secret", "response-header-secret", "request-secret", "hiddenDsn",
        "hiddenQuery", "hiddenBearer", "hiddenApiKey",
    ))
    assert len(note) < 1024


def test_unreadable_log_keeps_http_failure(endpoint, tmp_path):
    healthy, note = probe(target(endpoint[0] + "/error", tmp_path / "missing"))
    assert not healthy and "HTTP 503" in note and "日志暂不可读" in note


@pytest.mark.parametrize("path", ["/missing", "/internal"])
def test_guidance_ignores_generated_hints(endpoint, path):
    healthy, note = probe(target(endpoint[0] + path))
    assert not healthy and "建议核查" not in note


def test_guidance_lookup_error_preserves_original_evidence(endpoint, monkeypatch):
    def unavailable(*args, **kwargs):
        raise RuntimeError("lookup unavailable")

    monkeypatch.setattr(probes.runbooks, "retrieve", unavailable)
    healthy, note = probe(target(endpoint[0] + "/error"))
    assert not healthy and "HTTP 503" in note and "建议核查" not in note


@pytest.mark.parametrize("error, category", [
    (socket.gaierror("private-host"), "DNS"),
    (ConnectionRefusedError("private-host"), "TCP"),
    (ssl.SSLError("private-host"), "TLS"),
    (TimeoutError("private-host"), "超时"),
])
def test_network_failures_are_classified(error, category, monkeypatch):
    async def fail(*args, **kwargs):
        raise httpx.ConnectError("private-host") from error

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fail)
    healthy, note = probe(target("http://example.invalid/health"))
    assert not healthy and category in note and "private-host" not in note


def test_timed_out_connection_is_closed_and_next_probe_can_recover():
    async def exercise():
        requests = []
        disconnected = asyncio.Event()

        async def handle(reader, writer):
            try:
                request = await reader.readuntil(b"\r\n\r\n")
                requests.append(request)
                if len(requests) == 1:
                    writer.write(b"HTTP/1.1 200 OK\r\nX-Incomplete: ")
                    await writer.drain()
                    await reader.read()
                    disconnected.set()
                else:
                    writer.write(b"HTTP/1.1 204 No Content\r\n\r\n")
                    await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        async with await asyncio.start_server(handle, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            monitored = target(f"http://127.0.0.1:{port}/health", timeout=0.25)
            start = monotonic()
            healthy, note = await probes.probe_async(monitored)
            assert not healthy and "超时" in note and monotonic() - start < 1.5
            healthy, note = await probes.probe_async(monitored)
            assert healthy and "204" in note
            await asyncio.wait_for(disconnected.wait(), timeout=1)
            assert len(requests) == 2

    asyncio.run(exercise())
