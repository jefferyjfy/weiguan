"""Start the local task service and open its interactive API page."""
import argparse
import errno
import http.client
import json
import os
import socket
import threading
import time
import urllib.request
import webbrowser
from contextlib import ExitStack, closing

import uvicorn
from guanwei.config import get_worker_count

HOST = "127.0.0.1"
PORT = 8000
FALLBACK_PORT = 8010


def _local_json(port, route):
    """Return local JSON, or None for a protected Guanwei schema."""
    try:
        with closing(http.client.HTTPConnection(HOST, port, timeout=2)) as connection:
            connection.request("GET", route)
            with connection.getresponse() as response:
                if (route == "/openapi.json" and response.status in (401, 403)
                        and response.getheader("X-Guanwei-Service") == "guanwei"):
                    return None
                if response.status != 200:
                    return {}
                value = json.loads(response.read(1_048_576))
                return value if isinstance(value, dict) else {}
    except (OSError, ValueError, http.client.HTTPException):
        return {}


def _reuse(port, explicit_port, route, gateway_requested):
    schema = _local_json(port, "/openapi.json")
    if schema is not None:
        info = schema.get("info")
        if not isinstance(info, dict) or info.get("title") != "Guanwei Agent":
            return None
    if explicit_port is not None and explicit_port != port:
        print(f"Guanwei is already running on port {port}. Stop it before changing ports.")
        return 1
    if schema is None:
        print(f"Guanwei is already running on port {port}. Open it through your sign-in gateway.")
        return 0
    if gateway_requested:
        print(f"Guanwei on port {port} is in local mode. Restart it to apply gateway access settings.")
        return 1
    if route == "/monitor" and not _local_json(port, "/monitor/status").get("enabled"):
        print(f"Guanwei on port {port} has no active monitoring configuration. Restart it with --monitor-config.")
        return 1
    webbrowser.open(f"http://{HOST}:{port}{route}")
    print(f"Guanwei is already running on port {port}. Restart it to apply configuration changes.")
    return 0


def open_when_ready(server, page):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and not server.should_exit:
        if server.started:
            webbrowser.open(page)
            return
        time.sleep(0.2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task-workers", type=int, help="Task worker threads (1-64)")
    parser.add_argument("--monitor-config", metavar="FILE", help="Enable monitoring using a local JSON file")
    parser.add_argument("--port", type=int, help="Loopback port (1-65535, default 8000, fallback 8010)")
    args = parser.parse_args()
    if args.port is not None and not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if args.monitor_config:
        os.environ["GUANWEI_MONITOR_CONFIG"] = args.monitor_config
    route = "/monitor" if os.getenv("GUANWEI_MONITOR_CONFIG") else "/"
    gateway_requested = any(name in os.environ for name in ("GUANWEI_ACCESS_CONFIG", "GUANWEI_PROXY_TOKEN"))
    if args.task_workers is not None:
        os.environ["AGENT_WORKER_COUNT"] = str(args.task_workers)
    try:
        count = get_worker_count()
    except ValueError as exc:
        parser.error(str(exc))
    # Honor explicit environment configuration, then reuse the Windows proxy.
    proxies = urllib.request.getproxies()
    if not os.getenv("HTTPS_PROXY") and not os.getenv("https_proxy"):
        proxy = proxies.get("https")
        if proxy:
            os.environ["HTTPS_PROXY"] = proxy
    candidates = (args.port,) if args.port is not None else (PORT, FALLBACK_PORT)
    with ExitStack() as sockets:
        listener = None
        # Also check the normal ports when an explicit port is supplied. Two
        # servers must not run startup recovery against the same task database.
        for port in dict.fromkeys((*candidates, PORT, FALLBACK_PORT)):
            sock = sockets.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
            try:
                sock.bind((HOST, port))
            except OSError as exc:
                if exc.errno == errno.EADDRINUSE or getattr(exc, "winerror", None) == 10048:
                    reused = _reuse(port, args.port, route, gateway_requested)
                    if reused is not None:
                        return reused
                elif port in candidates and listener is None:
                    print(f"Cannot bind {HOST}:{port}: {exc}")
                    return 1
                continue
            if listener is None and port in candidates:
                listener, selected_port = sock, port
                listener.listen()
            else:
                sock.close()
        if listener is None:
            print(f"No available port at {HOST}. Ports already in use: {', '.join(map(str, candidates))}.")
            return 1
        page = f"http://{HOST}:{selected_port}{route}"
        server = uvicorn.Server(uvicorn.Config(
            "guanwei.interfaces.api:app", host=HOST, port=selected_port, log_level="info"
        ))
        if gateway_requested:
            print(f"Starting Guanwei on port {selected_port} with {count} task worker threads. "
                  "Open it through your sign-in gateway. Press Ctrl+C to stop.")
        else:
            threading.Thread(target=open_when_ready, args=(server, page), daemon=True).start()
            print(f"Starting Guanwei at {page} with {count} task worker threads. Press Ctrl+C to stop.")
        server.run(sockets=[listener])
        if not server.started:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
