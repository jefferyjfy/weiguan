import json
from contextlib import closing, nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from guanwei.agent import answer_generator
from guanwei.interfaces import api, knowledge_api
from guanwei.storage.database import connect


@pytest.fixture
def knowledge_gateway(tmp_path, monkeypatch):
    path = tmp_path / "tasks.db"
    config = tmp_path / "access.json"
    config.write_text(json.dumps({"users": {subject: {"knowledge": True} for subject in ("alice", "bob")}}))
    monkeypatch.setenv("GUANWEI_ACCESS_CONFIG", str(config))
    monkeypatch.setenv("GUANWEI_PROXY_TOKEN", "k" * 32)
    monkeypatch.setenv("AGENT_WORKER_COUNT", "1")
    monkeypatch.setenv("GUANWEI_MODEL_DAILY_CALLS", "10")
    monkeypatch.setenv("GUANWEI_MODEL_GLOBAL_DAILY_CALLS", "10")
    monkeypatch.setenv("GUANWEI_SUBMITS_PER_MINUTE", "30")
    monkeypatch.delenv("GUANWEI_MONITOR_CONFIG", raising=False)
    monkeypatch.delenv("GUANWEI_MODEL_DISABLED", raising=False)
    monkeypatch.setattr(api, "DB", path)

    # Only the provider and local vector/index lookup are substituted. The HTTP
    # middleware, model admission, audit, redaction, streaming and DB are real.
    provider = Mock()
    monkeypatch.setattr(knowledge_api, "create_client", lambda: nullcontext(provider))
    monkeypatch.setattr(answer_generator, "create_client", lambda: nullcontext(provider))
    retrieval = Mock(side_effect=lambda query: {"query": query, "sources": [{
        "text": "Pool stalled. password=evidenceTestSecret", "source": "runbook.md?token=linkTestSecret",
    }]})
    monkeypatch.setattr(knowledge_api, "search", retrieval)
    with TestClient(api.app) as client:
        yield client, path, provider, retrieval


def headers(subject="alice"):
    return {"X-Forwarded-User": subject, "X-Guanwei-Proxy-Token": "k" * 32}


def read_events(response):
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
    return [json.loads(line.removeprefix("data: ")) for line in response.text.splitlines() if line.startswith("data: ")]


def audit_rows(path):
    with closing(connect(path)) as db:
        return db.execute("SELECT actor, action, resource FROM security_audit ORDER BY id").fetchall()


def test_rewrite_then_stream_redacts_both_provider_inputs_sources_and_chunked_output(knowledge_gateway):
    client, path, provider, retrieval = knowledge_gateway
    rewrite = SimpleNamespace(status="completed", output_text="pool status token=rewriteTestSecret")
    stream = [SimpleNamespace(type="response.output_text.delta", delta="Pool stalled. password=generated"),
              SimpleNamespace(type="response.output_text.delta", delta="TestSecret [1]"),
              SimpleNamespace(type="response.completed")]
    verified = SimpleNamespace(status="completed", output_text=json.dumps({"verdicts": [
        {"line": 1, "supported": True, "quotes": [{"source": 1, "text": "Pool stalled."}]},
    ]}))
    provider.responses.create.side_effect = [rewrite, nullcontext(iter(stream)), verified]
    response = client.post("/knowledge/answer", headers=headers(), json={
        "question": "pool markerA password=questionTestSecret", "history": "markerB token=historyTestSecret", "rewrite": True,
    })
    events = read_events(response)
    assert [e["type"] for e in events] == ["sources", "delta", "done"]
    assert "Pool stalled." in events[1]["value"] and "[1]" in events[1]["value"]
    assert "***" in events[0]["value"][0]["text"] and "***" in events[1]["value"]
    assert "TestSecret" not in response.text
    retrieval.assert_called_once_with("pool status token=***")
    rewrite_args, answer_args, verify_args = (call.kwargs for call in provider.responses.create.call_args_list)
    assert json.loads(rewrite_args["input"]) == {"history": "markerB token=***", "question": "pool markerA password=***"}
    assert answer_args["stream"] and json.loads(answer_args["input"])["evidence"] == {"1": "Pool stalled. password=***"}
    assert "TestSecret" not in answer_args["input"]
    assert "TestSecret" not in verify_args["input"]
    assert audit_rows(path) == [("alice", "knowledge.search", "shared"), ("alice", "model.call", "knowledge.rewrite"),
                                ("alice", "model.call", "knowledge.answer"),
                                ("alice", "model.call", "knowledge.verify")]
    with closing(connect(path)) as db:
        assert db.execute("SELECT actor,calls FROM security_model_usage").fetchall() == [("alice", 3)]


@pytest.mark.parametrize("blocked, status, audit_action", [
    ("quota", 429, "model.rate_limited"), ("pause", 503, "model.disabled"),
])
def test_rewrite_and_stream_block_before_sdk_dispatch(knowledge_gateway, monkeypatch, blocked, status, audit_action):
    client, path, provider, retrieval = knowledge_gateway
    if blocked == "pause":
        (path.parent / "model.pause").touch()
    else:
        monkeypatch.setenv("GUANWEI_MODEL_DAILY_CALLS", "0")
    rewritten = client.post("/knowledge/search", headers=headers(), json={"question": "pool", "rewrite": True})
    assert rewritten.status_code == status
    retrieval.assert_not_called()
    response = client.post("/knowledge/answer", headers=headers(), json={"question": "pool"})
    events = read_events(response)
    assert [e["type"] for e in events] == ["sources", "error"]
    assert events[-1]["value"] == rewritten.json()["detail"]
    assert "TestSecret" not in response.text
    retrieval.assert_called_once_with("pool")
    provider.responses.create.assert_not_called()
    assert audit_rows(path) == [("alice", "knowledge.search", "shared"), ("alice", audit_action, "knowledge.rewrite"),
                                ("alice", "knowledge.search", "shared"), ("alice", audit_action, "knowledge.answer")]


def test_rate_limit_shared_across_knowledge_routes_and_scoped_to_operator(knowledge_gateway, monkeypatch):
    client, path, provider, retrieval = knowledge_gateway
    monkeypatch.setenv("GUANWEI_SUBMITS_PER_MINUTE", "1")
    search = client.post("/knowledge/search", headers=headers(), json={"question": "private marker"})
    assert search.status_code == 200 and "TestSecret" not in search.text
    assert client.post("/knowledge/answer", headers=headers(), json={"question": "other marker", "rewrite": True}).status_code == 429
    assert client.post("/knowledge/search", headers=headers("bob"), json={"question": "bob marker"}).status_code == 200
    assert [call.args[0] for call in retrieval.call_args_list] == ["private marker", "bob marker"]
    provider.responses.create.assert_not_called()
    assert audit_rows(path) == [("alice", "knowledge.search", "shared"), ("bob", "knowledge.search", "shared")]


@pytest.mark.parametrize(("rewrite", "queries"), [
    ("database pool token=recoveryTestSecret", ["pool", "database pool token=***"]),
    ("POOL", ["pool"]),
])
def test_answer_auto_recovers_empty_retrieval_once_under_one_submission(knowledge_gateway, monkeypatch, rewrite, queries):
    client, path, provider, retrieval = knowledge_gateway
    monkeypatch.setenv("GUANWEI_SUBMITS_PER_MINUTE", "1")
    retrieval.side_effect = lambda query: {"query": query, "sources": []}
    provider.responses.create.return_value = SimpleNamespace(status="completed", output_text=rewrite)

    response = client.post("/knowledge/answer", headers=headers(), json={"question": "pool"})

    assert [e["type"] for e in read_events(response)] == ["sources", "refusal", "done"]
    assert [call.args[0] for call in retrieval.call_args_list] == queries
    provider.responses.create.assert_called_once()
    assert "TestSecret" not in response.text
    assert ("alice", "model.call", "knowledge.recover") in audit_rows(path)
    with closing(connect(path)) as db:
        assert db.execute("SELECT actor,calls FROM security_model_usage").fetchall() == [("alice", 1)]


def test_verification_budget_exhaustion_withholds_buffered_claim(knowledge_gateway, monkeypatch):
    client, _, provider, retrieval = knowledge_gateway
    monkeypatch.setenv("GUANWEI_MODEL_DAILY_CALLS", "1")
    stream = [SimpleNamespace(type="response.output_text.delta", delta="DO_NOT_RELEASE [1]"),
              SimpleNamespace(type="response.completed")]
    provider.responses.create.return_value = nullcontext(iter(stream))

    response = client.post("/knowledge/answer", headers=headers(), json={"question": "pool"})

    assert [e["type"] for e in read_events(response)] == ["sources", "error"]
    assert "DO_NOT_RELEASE" not in response.text
    provider.responses.create.assert_called_once()
    retrieval.assert_called_once_with("pool")
