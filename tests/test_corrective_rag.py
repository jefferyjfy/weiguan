import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from guanwei.agent import answer_generator


def search_result(query, *excerpts):
    return {
        "query": query,
        "sources": [{"source": f"{query}-{number}.md", "text": text}
                    for number, text in enumerate(excerpts, 1)],
    }


def draft(*lines):
    chunks = [SimpleNamespace(type="response.output_text.delta", delta=line + "\n") for line in lines]
    return nullcontext(iter([*chunks, SimpleNamespace(type="response.completed")]))


def verdict(line, supported, *quotes):
    return {"line": line, "supported": supported,
            "quotes": [{"source": source, "text": quote} for source, quote in quotes]}


def verification(*verdicts):
    return SimpleNamespace(status="completed", output_text=json.dumps({"verdicts": verdicts}))


@pytest.fixture
def provider(monkeypatch):
    client = Mock()
    monkeypatch.setattr(answer_generator, "create_client", lambda: nullcontext(client))
    return client.responses.create


def events_for(result, recover):
    return [json.loads(event.removeprefix("data: "))
            for event in answer_generator.generate("Why did the job fail?", result, recover=recover)]


def test_unsupported_claim_with_valid_number_is_retrieved_again_before_draft_is_released(provider):
    old = search_result("first", "The old runbook lists disk alarms.")
    new = search_result("second", "The worker lost its database connection.")
    recover = Mock(return_value=new)
    provider.side_effect = [
        draft("Disk alarms are listed. [1]", "The disk was full. [1]"),
        verification(verdict(1, True, (1, "disk alarms")), verdict(2, False)),
        draft("The database connection was lost. [1]"),
        verification(verdict(1, True, (1, "lost its database connection"))),
    ]

    events = events_for(old, recover)

    recover.assert_called_once()
    assert recover.call_args.args[0] == "first" and recover.call_args.args[1]
    assert [e["value"].strip() for e in events if e["type"] == "delta"] == [
        "The database connection was lost. [1]"]
    assert [e["value"] for e in events if e["type"] == "sources"] == [new["sources"]]
    assert events[-1]["type"] == "done"
    assert provider.call_count == 4
    second_writer, second_verifier = [json.loads(call.kwargs["input"]) for call in provider.call_args_list[2:]]
    assert second_writer["standalone_query"] == second_verifier["standalone_query"] == "first"
    assert second_writer["retrieval_query"] == "second" and second_writer["correction"]
    assert second_verifier["question"] == "Why did the job fail?"
    assert "The disk was full." not in json.dumps([second_writer, second_verifier])


@pytest.mark.parametrize("wrong_reference", ["no citation", "answer [2]"])
def test_malformed_candidate_citations_fail_closed_after_one_recovery(provider, wrong_reference):
    result = search_result("first", "Look at the worker.")
    recover = Mock(return_value=search_result("second", "Inspect the logs."))
    provider.side_effect = [draft(wrong_reference), draft(wrong_reference)]

    events = events_for(result, recover)

    recover.assert_called_once()
    assert [e["type"] for e in events if e["type"] != "sources"] == ["refusal", "done"]
    assert provider.call_count == 2


@pytest.mark.parametrize(("claim", "quotes"), [
    ("Connection timed out. [1]", [(2, "Connection timed out.")]),
    ("Connection timed out. [1]", [(1, "A fabricated quotation.")]),
    ("Both manuals document the timeout. [1][2]", [(2, "Connection timed out.")]),
])
def test_verifier_rejects_invalid_quote_attribution_after_format_retry(provider, claim, quotes):
    result = search_result("first", "Only service startup is documented.", "Connection timed out.")
    recover = Mock()
    wrong_quote = verification(verdict(1, True, *quotes))
    provider.side_effect = [draft(claim), wrong_quote, wrong_quote]

    events = events_for(result, recover)

    assert [e["type"] for e in events] == ["sources", "error"]
    recover.assert_not_called()
    assert provider.call_count == 3
    verify_input = json.loads(provider.call_args_list[1].kwargs["input"])
    repair_input = json.loads(provider.call_args_list[2].kwargs["input"])
    assert repair_input["validation_error"]
    assert verify_input["claims"] == repair_input["claims"]
    if "[2]" not in claim:
        assert verify_input["claims"][0]["evidence"] == {"1": result["sources"][0]["text"]}


def test_malformed_verifier_json_can_be_corrected_without_new_retrieval(provider):
    recover = Mock()
    provider.side_effect = [
        draft("Error E7 is a timeout. [1]"),
        SimpleNamespace(status="completed", output_text="not json"),
        verification(verdict(1, True, (1, "E7 is a timeout"))),
    ]
    events = events_for(search_result("exact", "E7 is a timeout."), recover)
    assert [e["type"] for e in events] == ["sources", "delta", "done"]
    recover.assert_not_called()
    assert provider.call_count == 3


def test_zero_results_recover_once_and_refuse_without_calling_answer_model(provider):
    recover = Mock(return_value=search_result("second"))
    events = events_for(search_result("first"), recover)
    recover.assert_called_once()
    provider.assert_not_called()
    assert [e["type"] for e in events if e["type"] != "sources"] == ["refusal", "done"]


def test_provider_outage_during_verification_does_not_release_claim_or_start_retrieval(provider):
    result = search_result("first", "Error E7 means the worker timed out.")
    recover = Mock()
    provider.side_effect = [draft("The worker timed out. [1]"), ConnectionError("provider failure")]
    events = events_for(result, recover)
    recover.assert_not_called()
    assert [e["type"] for e in events if e["type"] != "sources"] == ["error"]
