from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import httpx
import openai

from guanwei.agent import answer_generator, orchestrator
from guanwei.models.client import call_model, create_client, create_response
from guanwei.security import limits
from guanwei.storage.database import connect


def test_daily_actor_and_global_budgets_are_atomic_and_reset_at_utc_midnight(tmp_path, monkeypatch):
    db = tmp_path / "usage.db"
    monkeypatch.setenv("GUANWEI_MODEL_DAILY_CALLS", "2")
    monkeypatch.setenv("GUANWEI_MODEL_GLOBAL_DAILY_CALLS", "5")
    last_second = datetime(2026, 12, 3, 23, 59, 59, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(limits, "time", lambda: last_second)

    def try_call(actor):
        try:
            with limits.model_context(db, actor, "test-task"):
                limits.before_model_call()
            return True
        except limits.RateLimited:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(try_call, ["same-user"] * 16)) == 2
        assert sum(pool.map(try_call, [f"user-{i}" for i in range(12)])) == 3
    monkeypatch.setattr(limits, "time", lambda: last_second + 1)
    assert try_call("same-user")
    with closing(connect(db)) as connection:
        assert connection.execute("SELECT SUM(calls) FROM security_model_usage").fetchone()[0] == 6
        assert connection.execute(
            "SELECT COUNT(*) FROM security_audit WHERE action='model.call'"
        ).fetchone()[0] == 6


def test_rolling_submit_rate_is_per_subject_and_atomic(tmp_path, monkeypatch):
    db = tmp_path / "usage.db"
    monkeypatch.setenv("GUANWEI_SUBMITS_PER_MINUTE", "2")
    monkeypatch.setattr(limits, "time", lambda: 59.5)

    def admit(_):
        try:
            limits.check_submit(db, "alice")
        except limits.RateLimited:
            return False
        return True

    with ThreadPoolExecutor(max_workers=6) as pool:
        assert sum(pool.map(admit, range(8))) == 2
    monkeypatch.setattr(limits, "time", lambda: 60.1)
    assert not admit(None)
    limits.check_submit(db, "other")
    monkeypatch.setattr(limits, "time", lambda: 119.5)
    assert admit(None)


def test_kill_switch_and_pause_file_stop_legacy_calls_before_provider(tmp_path, monkeypatch):
    db = tmp_path / "separate" / "usage.db"
    client = Mock()
    client.responses.create.side_effect = TimeoutError("simulated")
    messages = [{"role": "user", "content": "password=secret-for-test"}]
    monkeypatch.setenv("GUANWEI_MODEL_DAILY_CALLS", "1")
    with limits.model_context(db, "local", "legacy-task"):
        monkeypatch.setenv("GUANWEI_MODEL_DISABLED", "true")
        with pytest.raises(limits.ModelDisabled):
            call_model(client, "stub", messages, 10)
        monkeypatch.delenv("GUANWEI_MODEL_DISABLED")
        pause_file = db.parent / "model.pause"
        pause_file.touch()
        with pytest.raises(limits.ModelDisabled):
            call_model(client, "stub", messages, 10)
        client.responses.create.assert_not_called()
        pause_file.unlink()
        with pytest.raises(TimeoutError):
            call_model(client, "stub", messages, 10)
        assert "secret-for-test" not in str(client.responses.create.call_args)
        with pytest.raises(limits.RateLimited):
            call_model(client, "stub", messages, 10)
        assert client.responses.create.call_count == 1


def test_agent_charges_each_turn_and_audits_tool_without_query(tmp_path, monkeypatch):
    db = tmp_path / "usage.db"
    monkeypatch.setenv("GUANWEI_MODEL_DAILY_CALLS", "1")
    monkeypatch.setattr(orchestrator, "retrieve_with_trace", lambda _: {"runbooks": [], "retrieval": {}})
    client = Mock()
    call = SimpleNamespace(type="function_call", name="search_logs", arguments='{"query":"PRIVATE-LINE"}', call_id="1")
    client.responses.create.return_value = SimpleNamespace(status="completed", output=[call])
    with limits.model_context(db, "alice", "task-a"), pytest.raises(limits.RateLimited):
        orchestrator.run_agent(client, "stub", "why?", "ERROR PRIVATE-LINE")
    assert client.responses.create.call_count == 1
    with closing(connect(db)) as connection:
        events = connection.execute("SELECT actor, action, resource FROM security_audit ORDER BY id").fetchall()
    assert events == [
        ("alice", "model.call", "task-a"),
        ("alice", "tool.search_logs", "task-a"),
        ("alice", "model.rate_limited", "task-a"),
    ]


def test_streaming_generation_uses_supplied_context_at_actual_send(tmp_path, monkeypatch):
    db = tmp_path / "usage.db"
    monkeypatch.setenv("GUANWEI_MODEL_DAILY_CALLS", "0")
    client = Mock()
    monkeypatch.setattr(answer_generator, "create_client", lambda: nullcontext(client))
    result = {"query": "what?", "sources": [{"text": "password=secret-for-test"}]}
    stream = answer_generator.generate("what?", result, usage=(db, "alice", "knowledge.answer"))
    first = next(stream)
    assert "sources" in first and "secret-for-test" not in first
    with ThreadPoolExecutor(max_workers=1) as pool:
        assert "今日模型调用预算已用完" in pool.submit(next, stream).result()
    client.responses.create.assert_not_called()


def test_unscoped_supplied_sdk_uses_local_quota_without_hidden_retries(tmp_path, monkeypatch):
    db = tmp_path / "usage.db"
    monkeypatch.setattr(limits, "DB", db)
    monkeypatch.setenv("GUANWEI_MODEL_DAILY_CALLS", "1")
    requests = []

    def unavailable(request):
        requests.append(request)
        return httpx.Response(503, json={"error": {"message": "offline test"}})

    with openai.OpenAI(api_key="test", max_retries=2,
                       http_client=httpx.Client(transport=httpx.MockTransport(unavailable))) as client:
        with pytest.raises(openai.InternalServerError):
            create_response(client, model="stub", input="hello")
        assert len(requests) == 1 and client.max_retries == 2
        with pytest.raises(limits.RateLimited):
            create_response(client, model="stub", input="hello")
        (tmp_path / "model.pause").touch()
        with pytest.raises(limits.ModelDisabled):
            create_response(client, model="stub", input="hello")
    assert len(requests) == 1
    with closing(connect(db)) as connection:
        assert connection.execute("SELECT actor,calls FROM security_model_usage").fetchall() == [("local", 1)]


def test_factory_client_direct_dispatch_and_managed_dispatch_each_charge_once(tmp_path, monkeypatch):
    db = tmp_path / "usage.db"
    monkeypatch.setattr(limits, "DB", db)
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setenv("GUANWEI_MODEL_DAILY_CALLS", "2")
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={
            "id": "resp-test", "object": "response", "created_at": 0,
            "model": "stub", "status": "completed", "output": [],
        })

    def fake_http_client(**options):
        return httpx.Client(transport=httpx.MockTransport(respond), **options)

    monkeypatch.setattr(openai, "DefaultHttpxClient", fake_http_client)
    with create_client() as client:
        client.responses.create(model="stub", input="first")
        create_response(client, model="stub", input="second")
        with pytest.raises(openai.APIConnectionError) as error:
            client.responses.create(model="stub", input="third")
        assert isinstance(error.value.__cause__, limits.RateLimited)
    assert len(requests) == 2
    with closing(connect(db)) as connection:
        assert connection.execute("SELECT actor,calls FROM security_model_usage").fetchall() == [("local", 2)]
