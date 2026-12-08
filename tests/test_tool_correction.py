import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from guanwei.agent.orchestrator import run_agent
from guanwei.tools.executor import SearchArgumentError, execute_search
from guanwei.tools.log_search import search_logs


def tool_response(arguments, call_id="c1"):
    call = SimpleNamespace(type="function_call", name="search_logs", call_id=call_id,
                           arguments=arguments)
    return SimpleNamespace(status="completed", output=[call])


class ToolCorrectionTests(unittest.TestCase):
    def test_invalid_arguments_never_reach_the_search(self):
        cases = [
            ("{", "invalid_json"),
            ("[]", "invalid_object"),
            ("{}", "missing_field"),
            ('{"query":"ERROR","unexpected":1}', "extra_fields"),
            ('{"query":1}', "invalid_type"),
        ]
        with patch("guanwei.tools.executor.search_logs") as search:
            for arguments, code in cases:
                with self.subTest(code=code), self.assertRaises(SearchArgumentError) as error:
                    execute_search(tool_response(arguments).output[0], "ERROR")
                self.assertEqual(error.exception.code, code)
            search.assert_not_called()

    def test_feedback_reaches_model_and_corrected_query_runs_once(self):
        client = Mock()
        client.responses.create.side_effect = [
            tool_response("{}"),
            tool_response('{"query":"ERROR"}', "c2"),
            SimpleNamespace(status="completed", output=[], output_text="L2 reports a timeout.", model="m"),
        ]
        with patch("guanwei.tools.executor.search_logs", wraps=search_logs) as search, patch(
            "guanwei.agent.orchestrator.retrieve_with_trace", return_value={"runbooks": [], "retrieval": {}}
        ), patch("guanwei.agent.orchestrator.audit_tool") as audit:
            result = run_agent(client, "m", "What failed?", "start\nERROR timeout")
        correction = client.responses.create.call_args_list[1].kwargs
        self.assertEqual(correction["tool_choice"], "required")
        feedback = correction["input"][-1]
        self.assertEqual(feedback["call_id"], "c1")
        self.assertEqual(json.loads(feedback["output"])["error"]["code"], "missing_field")
        self.assertEqual(audit.call_count, 2)
        search.assert_called_once_with("start\nERROR timeout", "ERROR")
        self.assertEqual(result["tool_calls"][0]["hits"][0]["line"], 2)

    def test_persistent_error_returns_review_message_without_executing(self):
        client = Mock()
        client.responses.create.side_effect = [tool_response("{"), tool_response('{"query":123}', "c2")]
        with patch("guanwei.tools.executor.search_logs") as search:
            result = run_agent(client, "m", "question", "log")
        self.assertEqual(client.responses.create.call_count, 2)
        self.assertEqual(result["degraded_reason"], "invalid_tool_arguments")
        self.assertIn("人工核对", result["answer"])
        self.assertEqual(result["tool_calls"], [])
        search.assert_not_called()

    def test_plain_answer_cannot_bypass_pending_repair(self):
        client = Mock()
        client.responses.create.side_effect = [
            tool_response("{}"),
            SimpleNamespace(status="completed", output=[], output_text="An unsupported diagnosis.", model="m"),
        ]
        result = run_agent(client, "m", "question", "log")
        self.assertEqual(result["degraded_reason"], "invalid_tool_arguments")
        self.assertNotIn("unsupported diagnosis", result["answer"])

    def test_late_invalid_arguments_respect_existing_total_turn_budget(self):
        client = Mock()
        client.responses.create.side_effect = [
            tool_response('{"query":"first"}'),
            tool_response('{"query":"second"}', "c2"),
            tool_response("{}", "c3"),
        ]
        with patch("guanwei.agent.orchestrator.retrieve_with_trace", return_value={"runbooks": [], "retrieval": {}}):
            result = run_agent(client, "m", "question", "first\nsecond")
        self.assertEqual(client.responses.create.call_count, 3)
        self.assertEqual(result["degraded_reason"], "invalid_tool_arguments")
        self.assertEqual([c["query"] for c in result["tool_calls"]], ["first", "second"])

    def test_operational_errors_propagate_without_repair(self):
        client = Mock()
        client.responses.create.return_value = tool_response('{"query":"ERROR"}')
        with patch("guanwei.agent.orchestrator.execute_search", side_effect=ValueError("backend error")):
            with self.assertRaisesRegex(ValueError, "backend error"):
                run_agent(client, "m", "question", "log")
        client.responses.create.assert_called_once()
