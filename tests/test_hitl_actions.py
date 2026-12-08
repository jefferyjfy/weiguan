from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from guanwei.agent import actions
from guanwei.interfaces import api
from guanwei.memory import long_term


def test_hitl_approve_executes_once_and_saves_confirmed_memory(tmp_path):
    db_path = tmp_path / "agent.db"
    proposed = actions.propose(
        db_path,
        "save_confirmed_memory",
        {"scope": "service", "scope_key": "orders", "summary": "连接池耗尽，需扩容 max_connections"},
        "诊断完成后建议将根因写入长期记忆",
        target="orders",
        proposed_by="agent",
    )
    assert proposed["state"] == "pending"

    executed = actions.approve_and_execute(db_path, proposed["id"], "alice")
    assert executed["state"] == "executed"
    assert executed["decided_by"] == "alice"
    assert executed["result"]["scope_key"] == "orders"

    # Memory is persisted only after human approval.
    memories = long_term.recall(db_path, service="orders")
    assert len(memories) == 1
    assert "max_connections" in memories[0]["summary"]
    assert memories[0]["confirmed_by"] == "alice"

    # Second approval or reject must fail with ActionConflict (prevents double execution).
    with pytest.raises(actions.ActionConflict):
        actions.approve_and_execute(db_path, proposed["id"], "bob")
    with pytest.raises(actions.ActionConflict):
        actions.reject(db_path, proposed["id"], "bob")


def test_hitl_concurrent_approve_allows_only_one_winner(tmp_path):
    db_path = tmp_path / "agent.db"
    proposed = actions.propose(
        db_path,
        "create_ticket_draft",
        {"title": "Investigate OOM"},
        "OOM detected",
        target="billing",
    )
    executions = []

    def fake_exec(_path, action, actor):
        executions.append((action["id"], actor))
        return {"ok": True}

    def attempt(actor):
        try:
            return actions.approve_and_execute(db_path, proposed["id"], actor, executor=fake_exec)
        except actions.ActionConflict:
            return "conflict"

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(attempt, ["u1", "u2", "u3", "u4"]))

    winners = [o for o in outcomes if isinstance(o, dict)]
    conflicts = [o for o in outcomes if o == "conflict"]
    assert len(winners) == 1
    assert len(conflicts) == 3
    assert len(executions) == 1


def test_hitl_and_memories_api_endpoints(tmp_path, monkeypatch):
    db_path = tmp_path / "agent.db"
    monkeypatch.setattr(api, "DB", db_path)
    headers = {"content-type": "application/json"}

    with TestClient(api.app) as client:
        # Propose action
        resp = client.post(
            "/actions",
            json={
                "action_type": "create_ticket_draft",
                "params": {"title": "Fix 502"},
                "reason": "Gateway returned 502",
                "target": "gateway",
            },
            headers=headers,
        )
        assert resp.status_code == 201
        action_id = resp.json()["id"]

        # List pending actions
        listed = client.get("/actions", params={"state": "pending"})
        assert listed.status_code == 200
        assert any(item["id"] == action_id for item in listed.json()["actions"])

        # Reject action
        rejected = client.post(f"/actions/{action_id}/reject", headers=headers)
        assert rejected.status_code == 200
        assert rejected.json()["state"] == "rejected"

        # Approving an already rejected action returns 409
        conflict = client.post(f"/actions/{action_id}/approve", headers=headers)
        assert conflict.status_code == 409

        # Direct confirmed memory API
        mem = client.post(
            "/memories",
            json={
                "scope": "service",
                "scope_key": "gateway",
                "summary": "上游超时需检查连接保活配置",
            },
            headers=headers,
        )
        assert mem.status_code == 201
        recalled = client.get("/memories", params={"service": "gateway"})
        assert recalled.status_code == 200
        assert len(recalled.json()["memories"]) == 1
