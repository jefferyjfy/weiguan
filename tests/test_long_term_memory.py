import json
from types import SimpleNamespace

from guanwei.agent.orchestrator import run_agent
from guanwei.memory import long_term


def test_remember_and_recall_redacts_and_orders(tmp_path):
    db_path = tmp_path / "agent.db"
    assert long_term.recall(db_path, service="orders") == []

    long_term.remember(
        db_path,
        "service",
        "orders",
        "DB pool exhausted due to leak; token=sk-live-secret-999999",
        source_id="incident-1",
        confirmed_by="alice",
        now=100.0,
    )
    long_term.remember(
        db_path,
        "service",
        "orders",
        "Redis timeout caused by slow Lua script",
        source_id="incident-2",
        confirmed_by="bob",
        now=200.0,
    )

    recalled = long_term.recall_for_subject(db_path, "monitor:orders", limit=2)
    assert len(recalled) == 2
    assert recalled[0]["summary"] == "Redis timeout caused by slow Lua script"
    assert "sk-live-secret-999999" not in recalled[1]["summary"]


def test_orchestrator_injects_memories_only_when_provided():
    captured = []

    class FakeResponses:
        def create(self, **kwargs):
            captured.append(kwargs["input"])
            return SimpleNamespace(status="completed", output=[], output_text="根因已确认。", model="fake-model")

    fake_client = SimpleNamespace(responses=FakeResponses())

    # Without memories: payload matches legacy behavior (no historical_memories key).
    run_agent(fake_client, "fake-model", "为什么挂了？", "ERROR timeout", ci=True)
    first_payload = json.loads(captured[0][0]["content"])
    assert "historical_memories_reference_only" not in first_payload

    # With memories: payload includes redacted reference memories.
    run_agent(
        fake_client,
        "fake-model",
        "为什么挂了？",
        "ERROR timeout",
        ci=True,
        memories=["[service:orders / confirmed_root_cause] 上次因连接池耗尽导致超时"],
    )
    second_payload = json.loads(captured[1][0]["content"])
    assert second_payload["historical_memories_reference_only"] == [
        "[service:orders / confirmed_root_cause] 上次因连接池耗尽导致超时"
    ]
