from contextlib import closing
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from guanwei.agent import orchestrator
from guanwei.security.limits import model_context
from guanwei.storage.database import connect
from guanwei.tools.executor import SearchArgumentError, execute_window
from guanwei.tools.log_search import read_log_window
from guanwei.tools.registry import READ_LOG_WINDOW


def tool_call(name, arguments, call_id="c1"):
    return SimpleNamespace(type="function_call", name=name, arguments=json.dumps(arguments), call_id=call_id)


def response(call):
    return SimpleNamespace(status="completed", output=[call])


def answer():
    return SimpleNamespace(status="completed", output=[], output_text="L4 identifies the missing file.", model="m")


def test_physical_line_numbers_blank_lines_truncation_and_clipped_edges():
    log = "\r\n".join(["first", "", "x" * 500, "y" * 501, "last"]) + "\r\n"
    window = read_log_window(log, 1)
    assert window == {
        "start_line": 1, "end_line": 5, "total_lines": 5,
        "lines": [
            {"line": 1, "text": "first", "truncated": False},
            {"line": 2, "text": "", "truncated": False},
            {"line": 3, "text": "x" * 500, "truncated": False},
            {"line": 4, "text": "y" * 500, "truncated": True},
            {"line": 5, "text": "last", "truncated": False},
        ],
    }
    assert read_log_window(log, 5, 0)["lines"] == window["lines"][-1:]
    large = "\n".join(["line"] * 70)
    assert len(read_log_window(large, 30)["lines"]) == 21
    assert len(read_log_window(large, 30, 20)["lines"]) == 41


def test_direct_read_masks_multiline_secrets_before_selecting_and_truncating():
    log = "-----BEGIN PRIVATE KEY-----\nprivate material\n-----END PRIVATE KEY-----\n" + (
        "a" * 485 + " password=private-tail" + "x" * 100
    )
    assert read_log_window(log, 2, 0)["lines"][0]["text"] == "***"
    text = read_log_window(log, 4, 0)["lines"][0]["text"]
    assert text.endswith(" password=***")


@pytest.mark.parametrize("log, center, radius, code", [
    ("line", True, 0, "invalid_type"), ("line", 1, False, "invalid_type"),
    ("line", "private", 0, "invalid_type"), ("line", 1, 1.0, "invalid_type"),
    ("line", 0, 0, "out_of_range"), ("line", 2, 0, "out_of_range"),
    ("", 1, 0, "out_of_range"), ("line", 1, -1, "out_of_range"), ("line", 1, 21, "out_of_range"),
])
def test_window_rejects_non_integer_arguments_and_bounds(log, center, radius, code):
    with pytest.raises(SearchArgumentError) as error:
        read_log_window(log, center, radius)
    assert error.value.code == code
    assert "private" not in str(error.value)


def test_strict_schema_and_static_field_errors():
    schema = READ_LOG_WINDOW["parameters"]
    assert READ_LOG_WINDOW["strict"] is True and schema["additionalProperties"] is False
    assert set(schema["required"]) == set(schema["properties"]) == {"center_line", "radius"}
    assert schema["properties"]["radius"] == {"type": "integer", "minimum": 0, "maximum": 20}
    for args, code in [([], "invalid_object"), ({"center_line": 1}, "missing_field"),
                       ({"center_line": 1, "radius": 0, "private-field": "private-value"}, "extra_fields")]:
        with pytest.raises(SearchArgumentError) as error:
            execute_window(tool_call("read_log_window", args), "task log")
        assert error.value.code == code and "private" not in str(error.value)
    duplicate = SimpleNamespace(name="read_log_window",
                                arguments='{"center_line":"private","center_line":1,"radius":0}')
    with pytest.raises(SearchArgumentError) as error:
        execute_window(duplicate, "task log")
    assert error.value.code == "invalid_json" and "private" not in str(error.value)


def test_mixed_tools_share_turns_audit_and_use_only_current_redacted_log(tmp_path, monkeypatch):
    anchor = {"line": 2, "text": "ERROR: compile", "score": 1}
    monkeypatch.setattr(orchestrator, "prepare_ci_context", lambda _: {
        "ci": True, "ci_route": "ranked", "ci_evidence": [anchor],
    })
    db = tmp_path / "audit.db"
    log = "step\nERROR: compile\npassword=sensitive-test-value\nmissing config.toml"
    client = Mock()
    client.responses.create.side_effect = [
        response(tool_call("search_logs", {"query": "compile"})),
        response(tool_call("read_log_window", {"center_line": 2, "radius": 2}, "c2")),
        response(tool_call("read_log_window", {"center_line": 4, "radius": 0}, "c3")),
        answer(),
    ]
    with model_context(db, "alice", "task-a"):
        result = orchestrator.run_agent(client, "stub", "Why?", log, ci=True)
    requests = [call.kwargs for call in client.responses.create.call_args_list]
    assert [r["tool_choice"] for r in requests] == ["auto", "auto", "auto", "none"]
    assert [spec["name"] for spec in requests[0]["tools"]] == ["search_logs", "read_log_window"]
    assert "missing config.toml" not in requests[0]["input"][0]["content"]
    window = json.loads(requests[2]["input"][-1]["output"])
    assert window["lines"][2]["text"] == "password=***"
    assert window["lines"][3]["text"] == "missing config.toml"
    assert "sensitive-test-value" not in str((requests, result))
    assert result["model_calls"] == 4 and len(result["tool_calls"]) == 3
    assert result["tool_calls"][1]["center_line"] == 2 and result["tool_calls"][1]["radius"] == 2
    with closing(connect(db)) as connection:
        audit = connection.execute(
            "SELECT actor,action,resource FROM security_audit WHERE action LIKE 'tool.%' ORDER BY id"
        ).fetchall()
    assert audit == [("alice", "tool." + name, "task-a")
                     for name in ["search_logs", "read_log_window", "read_log_window"]]


def test_invalid_model_arguments_are_removed_from_replayed_history():
    bad = tool_call("read_log_window", {"center_line": "sensitive-test-value", "radius": 2})
    client = Mock()
    client.responses.create.side_effect = [
        response(bad), response(tool_call("read_log_window", {"center_line": 1, "radius": 0}, "c2")), answer(),
    ]
    result = orchestrator.run_agent(client, "stub", "Why?", "line")
    repair = client.responses.create.call_args_list[1].kwargs
    assert "sensitive-test-value" not in str((repair, result))
    assert json.loads(repair["input"][-1]["output"])["error"]["code"] == "invalid_type"
    assert repair["tool_choice"] == "required"
    assert [call["tool"] for call in result["tool_calls"]] == ["read_log_window"]
