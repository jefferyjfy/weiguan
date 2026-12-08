import json
from contextlib import closing
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from guanwei.interfaces import api, knowledge_api
from guanwei.monitoring import store
from guanwei.storage import database, task_store


@pytest.fixture
def policy(tmp_path, monkeypatch):
    db_path = tmp_path / "tasks.db"
    config = tmp_path / "access.json"
    config.write_text(json.dumps({"users": {
        "operator": {"view": ["orders"], "knowledge": True},
        "analyst": {"view": ["billing"]},
    }}), encoding="utf-8")
    monkeypatch.setattr(api, "DB", db_path)
    monkeypatch.setenv("GUANWEI_ACCESS_CONFIG", str(config))
    monkeypatch.setenv("GUANWEI_PROXY_TOKEN", "x" * 32)
    monkeypatch.delenv("GUANWEI_MONITOR_CONFIG", raising=False)
    monkeypatch.setenv("AGENT_WORKER_COUNT", "1")
    return db_path


def headers(subject):
    return {"X-Forwarded-User": subject, "X-Guanwei-Proxy-Token": "x" * 32}


def test_personal_task_and_sse_are_scoped_to_authenticated_owner(policy):
    body = {"question": "Which test failed?", "log": "ERROR private test marker", "preview": True, "ci": True}
    with TestClient(api.app) as client:
        submitted = {}
        for subject in ("operator", "analyst"):
            identity = {**headers(subject), "Idempotency-Key": "this-request"}
            response = client.post("/tasks", headers=identity, json=body)
            assert response.status_code == 202
            assert client.post("/tasks", headers=identity, json=body).json() == response.json()
            submitted[subject] = response.json()["task_id"]
        assert submitted["operator"] != submitted["analyst"]

        for subject, other in [("operator", "analyst"), ("analyst", "operator")]:
            url = "/tasks/" + submitted[subject]
            assert client.get(url, headers=headers(subject)).status_code == 200
            allowed_stream = client.get(url + "/events", headers=headers(subject))
            assert allowed_stream.headers["content-type"].startswith("text/event-stream")
            assert '"state": "done"' in allowed_stream.text
            for suffix in ("", "/events"):
                forbidden = client.get(url + suffix, headers=headers(other))
                unknown = client.get("/tasks/no-such-task" + suffix, headers=headers(other))
                assert forbidden.status_code == unknown.status_code == 404
                assert forbidden.json() == unknown.json()
                assert client.get(url + suffix).status_code == 401


def test_legacy_and_target_diagnoses_use_separate_visibility(policy, monkeypatch):
    # Prepare terminal legacy and monitor records before the normal worker startup.
    # The live diagnosis is marked finished so this fixture needs no model call.
    database.initialize(policy)
    store.initialize(policy)
    store.record(policy, "orders", False, "HTTP 503", failures=1, recoveries=1, now=1, live_diagnosis=True)
    incident, = store.snapshot(policy)["incidents"]
    incident_task = incident["diagnosis_task_id"]
    with closing(database.connect(policy)) as db, db:
        db.execute("INSERT INTO tasks(id,state,messages,preview,result) VALUES (?,?,?,?,?)",
                   ("legacy-local", "done", "[]", 1, json.dumps({"answer": "old local result"})))
        task_store.finish(db, incident_task, "done", {"answer": "orders diagnosis"})

    with TestClient(api.app) as client:
        for suffix in ("", "/events"):
            monitored = "/tasks/" + incident_task + suffix
            assert "orders diagnosis" in client.get(monitored, headers=headers("operator")).text
            assert client.get(monitored, headers=headers("analyst")).status_code == 404
            for user in ("operator", "analyst"):
                assert client.get("/tasks/legacy-local" + suffix, headers=headers(user)).status_code == 404
    monkeypatch.delenv("GUANWEI_ACCESS_CONFIG")
    monkeypatch.delenv("GUANWEI_PROXY_TOKEN")
    with TestClient(api.app) as client:
        assert client.get("/tasks/legacy-local").json()["result"]["answer"] == "old local result"


def test_knowledge_permission_covers_page_search_and_answer(policy, monkeypatch):
    retrieval = Mock(side_effect=lambda query: {"query": query, "sources": []})
    rewrite = Mock(return_value="orders service")
    monkeypatch.setattr(knowledge_api, "search", retrieval)
    monkeypatch.setattr(knowledge_api, "_rewrite_query", rewrite)
    with TestClient(api.app) as client:
        assert client.get("/knowledge", headers=headers("analyst")).status_code == 403
        assert client.get("/knowledge", headers=headers("operator")).status_code == 200
        for route in ("/knowledge/search", "/knowledge/answer"):
            assert client.post(route, headers=headers("analyst"), json={"question": "orders"}).status_code == 403
            assert client.post(route, json={"question": "orders"}).status_code == 401
        retrieval.assert_not_called()
        rewrite.assert_not_called()
        assert client.post("/knowledge/search", headers=headers("operator"), json={"question": "orders"}).is_success
        allowed = client.post("/knowledge/answer", headers=headers("operator"), json={"question": "orders"})
        assert allowed.is_success and '"refusal"' in allowed.text
        rewrite.assert_called_once()
        assert [call.args[0] for call in retrieval.call_args_list] == ["orders", "orders", "orders service"]
