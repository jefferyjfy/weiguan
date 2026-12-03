"""Start the local task service and open its interactive API page."""
import argparse
import json
import os
import socket
import threading
import time
import urllib.request
import webbrowser

import uvicorn
from guanwei.config import get_worker_count

HOST = "127.0.0.1"
PORT = 8000
PAGE = f"http://{HOST}:{PORT}/"


def existing_service():
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://{HOST}:{PORT}/openapi.json", timeout=2) as response:
            return json.load(response).get("info", {}).get("title") == "Guanwei Agent"
    except (OSError, ValueError):
        return False


def open_when_ready(server):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and not server.should_exit:
        if server.started:
            webbrowser.open(PAGE)
            return
        time.sleep(0.2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task-workers", type=int, help="Task worker threads (1-64)")
    args = parser.parse_args()
    if args.task_workers is not None:
        os.environ["AGENT_WORKER_COUNT"] = str(args.task_workers)
    try:
        count = get_worker_count()
    except ValueError as exc:
        parser.error(str(exc))
    if existing_service():
        webbrowser.open(PAGE)
        print("Service is already running. Restart it to apply worker count changes. Opened its API page.")
        return 0
    # Honor explicit environment configuration, then reuse the Windows proxy.
    proxies = urllib.request.getproxies()
    if not os.getenv("HTTPS_PROXY") and not os.getenv("https_proxy"):
        proxy = proxies.get("https")
        if proxy:
            os.environ["HTTPS_PROXY"] = proxy
    # Bind before starting workers so a duplicate launch cannot interrupt tasks.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        try:
            listener.bind((HOST, PORT))
        except OSError:
            if existing_service():
                webbrowser.open(PAGE)
                return 0
            print("Cannot bind port 8000. Another application or network restriction is blocking it.")
            return 1
        server = uvicorn.Server(uvicorn.Config(
            "guanwei.interfaces.api:app", host=HOST, port=PORT, log_level="info"
        ))
        threading.Thread(target=open_when_ready, args=(server,), daemon=True).start()
        print(f"Starting {count} task worker threads. Keep this window open. Press Ctrl+C to stop.")
        server.run(sockets=[listener])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
