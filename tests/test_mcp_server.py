import io
import json

from guanwei.agent import actions as hitl_actions
from guanwei.interfaces.mcp_server import MCPServer
from guanwei.memory import long_term
from guanwei.monitoring import store as monitor_store
from guanwei.storage import task_store


def test_mcp_initialize_and_tools_list(tmp_path):
    server = MCPServer(db_path=tmp_path / "agent.db")
    init = server.handle_request({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2024-11-05"},
    })
    assert init["result"]["serverInfo"]["name"] == "guanwei-agent"
    assert "tools" in init["result"]["capabilities"]

    # Notifications (no id) must return None.
    assert server.handle_request({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None

    listed = server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = {tool["name"] for tool in listed["result"]["tools"]}
    assert names == {
        "search_knowledge",
        "preview_ci_log",
        "get_monitor_status",
        "submit_diagnosis",
        "get_task_status",
        "list_pending_tickets",
        "confirm_ticket_action",
    }


def test_mcp_preview_ci_log_redacts_secrets(tmp_path):
    server = MCPServer(db_path=tmp_path / "agent.db")
    resp = server.handle_request({
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {
            "name": "preview_ci_log",
            "arguments": {"log": "ERROR: auth failed with Bearer sk-secret-token-1234567890\n"},
        },
    })
    assert resp["result"]["isError"] is False
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["ci_route"] == "full"
    assert "sk-secret-token-1234567890" not in json.dumps(payload)


def test_mcp_monitor_status_idempotent_submit_and_task_status(tmp_path):
    db_path = tmp_path / "agent.db"
    monitor_store.initialize(db_path)
    monitor_store.record(db_path, "orders", False, "HTTP 503", failures=1, recoveries=1, now=100.0)

    server = MCPServer(db_path=db_path)
    snap_resp = server.handle_request({
        "jsonrpc": "2.0",
        "id": 4,
        "method": "tools/call",
        "params": {"name": "get_monitor_status", "arguments": {"limit": 5}},
    })
    assert snap_resp["result"]["isError"] is False
    snap = json.loads(snap_resp["result"]["content"][0]["text"])
    assert len(snap["incidents"]) == 1
    assert snap["incidents"][0]["target"] == "orders"

    # Submit with Idempotency-Key twice with identical input -> same task_id.
    req = {
        "jsonrpc": "2.0",
        "id": 5,
        "method": "tools/call",
        "params": {
            "name": "submit_diagnosis",
            "arguments": {
                "question": "Why did build fail?",
                "log": "AssertionError: expected 200 got 500",
                "idempotency_key": "mcp-retry-1",
            },
        },
    }
    first = json.loads(server.handle_request(req)["result"]["content"][0]["text"])
    second = json.loads(server.handle_request(req)["result"]["content"][0]["text"])
    assert first["task_id"] == second["task_id"]
    assert task_store.lookup(first["task_id"], db_path)["state"] == "queued"

    task_store.save_checkpoint(db_path, first["task_id"], "denoise_and_route", {"kept_lines": 12})
    status_resp = server.handle_request({
        "jsonrpc": "2.0",
        "id": 6,
        "method": "tools/call",
        "params": {"name": "get_task_status", "arguments": {"task_id": first["task_id"]}},
    })
    assert status_resp["result"]["isError"] is False
    status_payload = json.loads(status_resp["result"]["content"][0]["text"])
    assert status_payload["state"] == "queued"
    assert status_payload["completed_steps"] == ["denoise_and_route"]

    # Different input with same Idempotency-Key -> isError True.
    conflict_req = json.loads(json.dumps(req))
    conflict_req["params"]["arguments"]["question"] = "Different question"
    conflict = server.handle_request(conflict_req)
    assert conflict["result"]["isError"] is True


def test_mcp_ticket_list_and_confirmation_flow(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_REPO", raising=False)
    db_path = tmp_path / "agent.db"
    draft = hitl_actions.propose(
        db_path,
        "create_ticket_draft",
        {
            "title": "PostgreSQL pool exhausted",
            "summary": "orders-service connection leak on checkout endpoint",
            "evidence_lines": ["L42 FATAL: remaining connection slots are reserved"],
        },
        "诊断高置信定位连接池泄漏",
        target="orders",
    )

    server = MCPServer(db_path=db_path, actor="ops-admin")
    listed_resp = server.handle_request({
        "jsonrpc": "2.0",
        "id": 10,
        "method": "tools/call",
        "params": {"name": "list_pending_tickets", "arguments": {"state": "pending"}},
    })
    assert listed_resp["result"]["isError"] is False
    listed = json.loads(listed_resp["result"]["content"][0]["text"])
    assert len(listed["actions"]) == 1 and listed["actions"][0]["id"] == draft["id"]

    confirm_resp = server.handle_request({
        "jsonrpc": "2.0",
        "id": 11,
        "method": "tools/call",
        "params": {
            "name": "confirm_ticket_action",
            "arguments": {"action_id": draft["id"], "decision": "approve"},
        },
    })
    assert confirm_resp["result"]["isError"] is False
    confirmed = json.loads(confirm_resp["result"]["content"][0]["text"])
    assert confirmed["state"] == "executed"
    assert confirmed["result"]["provider"] == "local_db"
    assert confirmed["result"]["ticket_id"]

    memories = long_term.recall_by_error_signature(
        db_path,
        "FATAL: remaining connection slots are reserved",
        service="orders",
    )
    assert len(memories) == 1
    assert "connection leak" in memories[0]["summary"]


def test_mcp_serve_stdio_roundtrip(tmp_path):
    server = MCPServer(db_path=tmp_path / "agent.db")
    stdin = io.StringIO(
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n"
        + "{bad json\n"
    )
    stdout = io.StringIO()
    server.serve_stdio(stdin=stdin, stdout=stdout)
    lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert lines[0] == {"jsonrpc": "2.0", "id": 1, "result": {}}
    assert lines[1]["error"]["code"] == -32700
