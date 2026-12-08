import errno
import sys
from unittest.mock import MagicMock, Mock

import pytest

from guanwei import main as launcher


@pytest.fixture
def launch(monkeypatch):
    busy = {}
    opened = Mock()
    run = Mock()
    status = {}

    def socket_factory(*args):
        sock = MagicMock()
        sock.__enter__.return_value = sock

        def bind(address):
            if address[1] in busy:
                raise busy[address[1]]

        sock.bind.side_effect = bind
        return sock

    monkeypatch.delenv("GUANWEI_MONITOR_CONFIG", raising=False)
    monkeypatch.delenv("GUANWEI_ACCESS_CONFIG", raising=False)
    monkeypatch.delenv("GUANWEI_PROXY_TOKEN", raising=False)
    monkeypatch.setattr(launcher.socket, "socket", socket_factory)
    monkeypatch.setattr(launcher, "_local_json", lambda port, route: status.get((port, route), {}))
    monkeypatch.setattr(launcher.webbrowser, "open", opened)
    monkeypatch.setattr(launcher.uvicorn, "Server", lambda config: Mock(started=True, should_exit=False, run=run))
    monkeypatch.setattr(launcher.threading, "Thread",
                        lambda target, args, daemon: Mock(start=lambda: target(*args)))

    def start(*args):
        monkeypatch.setattr(sys, "argv", ["guanwei", *args])
        return launcher.main()

    return start, busy, status, opened, run


def test_default_falls_back_and_opens_actual_monitor_port(launch):
    start, busy, _, opened, run = launch
    busy[8000] = OSError(errno.EADDRINUSE, "in use")
    assert start("--monitor-config", "monitor.json") == 0
    run.assert_called_once()
    opened.assert_called_once_with("http://127.0.0.1:8010/monitor")


def test_explicit_port_never_falls_back(launch):
    start, busy, _, opened, run = launch
    busy[8555] = OSError(errno.EADDRINUSE, "in use")
    assert start("--port", "8555") == 1
    opened.assert_not_called()
    run.assert_not_called()


def test_explicit_port_is_used_and_existing_service_on_another_port_is_respected(launch):
    start, busy, status, opened, run = launch
    assert start("--port", "8555") == 0
    opened.assert_called_once_with("http://127.0.0.1:8555/")
    busy[8000] = OSError(errno.EADDRINUSE, "in use")
    status[8000, "/openapi.json"] = {"info": {"title": "Guanwei Agent"}}
    assert start("--port", "8555") == 1
    run.assert_called_once()


def test_permission_failure_is_visible(launch, capsys):
    start, busy, _, _, run = launch
    busy[8000] = OSError(errno.EACCES, "access denied")
    assert start() == 1
    assert "access denied" in capsys.readouterr().out
    run.assert_not_called()


@pytest.mark.parametrize("enabled", [True, False, None])
def test_relaunch_discovers_fallback_even_if_default_is_free(launch, enabled):
    start, busy, status, opened, run = launch
    busy[8010] = OSError(errno.EADDRINUSE, "in use")
    status[8010, "/openapi.json"] = {"info": {"title": "Guanwei Agent"}}
    if enabled is not None:
        status[8010, "/monitor/status"] = {"enabled": enabled}
    assert start("--monitor-config", "monitor.json") == (0 if enabled else 1)
    run.assert_not_called()
    if enabled:
        opened.assert_called_once_with("http://127.0.0.1:8010/monitor")
    else:
        opened.assert_not_called()


@pytest.mark.parametrize("port", ["0", "65536"])
def test_invalid_explicit_port(launch, port):
    start, *_ = launch
    with pytest.raises(SystemExit) as exc:
        start("--port", port)
    assert exc.value.code == 2


@pytest.mark.parametrize(("code", "marker", "expected"), [
    (401, "guanwei", None), (403, "guanwei", None), (401, None, {}), (403, "other", {}),
])
def test_probe_recognizes_only_marked_gateway_denials(monkeypatch, code, marker, expected):
    connection = MagicMock()
    response = connection.getresponse.return_value.__enter__.return_value
    response.status = code
    response.getheader.return_value = marker
    monkeypatch.setattr(launcher.http.client, "HTTPConnection", lambda host, port, timeout: connection)
    assert launcher._local_json(8000, "/openapi.json") == expected
    connection.request.assert_called_once_with("GET", "/openapi.json")
    response.getheader.assert_called_once_with("X-Guanwei-Service")
    response.read.assert_not_called()
    connection.close.assert_called_once()


def test_existing_gateway_instance_reused_without_direct_browser(launch, capsys):
    start, busy, status, opened, run = launch
    busy[8010] = OSError(errno.EADDRINUSE, "in use")
    status[8010, "/openapi.json"] = None
    assert start("--monitor-config", "monitor.json") == 0
    assert "sign-in gateway" in capsys.readouterr().out
    opened.assert_not_called()
    run.assert_not_called()


def test_start_gateway_and_reject_existing_local_instance(launch, monkeypatch):
    start, busy, status, opened, run = launch
    monkeypatch.setenv("GUANWEI_ACCESS_CONFIG", "access.json")
    monkeypatch.setenv("GUANWEI_PROXY_TOKEN", "x" * 32)
    assert start() == 0
    busy[8000] = OSError(errno.EADDRINUSE, "in use")
    status[8000, "/openapi.json"] = {"info": {"title": "Guanwei Agent"}}
    assert start() == 1
    run.assert_called_once()
    opened.assert_not_called()
