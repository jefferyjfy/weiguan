"""Replay a bundled synthetic CI case through the running task API."""
import argparse
import json
import time

import httpx

from guanwei.interfaces.ci_examples import example_logs


def replay(client, case_id, preview=False):
    log = example_logs()[str(case_id)]
    response = client.post("/tasks", json={
        "question": "这次 CI 为什么失败？请引用日志行号并给出下一步建议。",
        "log": log, "ci": True, "preview": preview,
    })
    response.raise_for_status()
    task_id = response.json()["task_id"]
    deadline = time.monotonic() + 150
    while time.monotonic() < deadline:
        response = client.get(f"/tasks/{task_id}")
        response.raise_for_status()
        task = response.json()
        if task["state"] in {"done", "failed"}:
            return {"case": case_id, "task_id": task_id, **task}
        time.sleep(0.2)
    raise TimeoutError(f"Task {task_id} is still pending")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", type=int, choices=[int(key) for key in example_logs()], default=5)
    parser.add_argument("--preview", action="store_true")
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    # Loopback tasks should reach Uvicorn directly, even with a Windows system proxy.
    local = httpx.URL(args.url).host in {"127.0.0.1", "localhost", "::1"}
    with httpx.Client(base_url=args.url, trust_env=not local) as client:
        result = replay(client, args.case, args.preview)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(0 if result["state"] == "done" else 1)
