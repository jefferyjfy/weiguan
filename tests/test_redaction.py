import json

from guanwei.security.redaction import redact, redact_data, redact_monitor


def test_credentials_do_not_change_line_numbers_or_strip_troubleshooting_urls():
    original = (
        "Downloading https://pypi.org/simple/wheel/ (retry 3)\r\n"
        "upstream https://user:private-dsn@db.local/orders?trace=124&access_token=private-access&attempt=2\r\n"
        "Authorization: Bearer private-header\r\n"
        "Cookie: sid=private-cookie; theme=private-theme\n"
        "env DB_PASSWORD='quoted private value' problem=timeout\n"
        "request /pay?%61pi_key=private-query&retry=1\n"
        "login --client-secret private-cli failed\n"
        "ERROR TLS handshake failed"
    )
    safe = redact(original)
    assert safe.count("\r\n") == original.count("\r\n") and len(safe.splitlines()) == 8
    assert "private" not in safe
    assert "https://pypi.org/simple/wheel/" in safe
    assert "db.local/orders?trace=124&access_token=***&attempt=2" in safe
    assert "problem=timeout" in safe and "retry=1" in safe and "ERROR TLS handshake failed" in safe
    assert redact(safe) == safe


def test_unlabelled_provider_tokens_basic_auth_and_pem_blocks():
    original = (
        "FAIL signing\n-----BEGIN RSA PRIVATE KEY-----\r\nsecret-key-material\r\n"
        "-----END RSA PRIVATE KEY-----\r\n"
        "auth Basic UHJpdmF0ZQ== github_pat_exampletoken sk-proj-abcd AKIAABCDEFGHIJKLMNOP\n"
        "eyJabc.def.ghi\nstack line 22"
    )
    safe = redact(original)
    assert safe.splitlines()[0] == "FAIL signing" and safe.splitlines()[-1] == "stack line 22"
    assert len(safe.splitlines()) == len(original.splitlines())
    assert all(value not in safe for value in (
        "PRIVATE KEY", "key-material", "UHJpdmF0ZQ", "exampletoken", "proj-abcd", "AKIA", "eyJabc",
    ))
    assert "cutoff-leak" not in redact("-----BEGIN OPENSSH PRIVATE KEY-----\ncutoff-leak")


def test_nested_json_fields_keep_valid_json_and_later_error_fields():
    raw = json.dumps({"error": "timeout", "password": 'with space \\" secret', "credentials": {
        "bundle": ["value}", "other"], "more": "secret",
    }, "exit_code": 3}, indent=2)
    safe = redact(raw)
    assert len(raw.splitlines()) == len(safe.splitlines())
    assert json.loads(safe) == {"error": "timeout", "password": "***", "credentials": "***", "exit_code": 3}
    assert redact(safe) == safe
    assert json.loads(redact('{"token":\n  "example", "retry": 2}'))["token"] == "***"


def test_legacy_nested_data_preserves_non_secret_types_without_mutating_source():
    old = {"id": 7, "logs": ["status=ok", {"proxy-authorization": "old secret"}], "result": None}
    assert redact_data(old) == {
        "id": 7, "logs": ["status=ok", {"proxy-authorization": "***"}], "result": None,
    }
    assert old["logs"][1]["proxy-authorization"] == "old secret"


def test_monitor_logs_suppress_all_urls_queries_and_sensitive_suffixes():
    text = "ERROR https://pypi.org/simple/wheel/ /pay?debug=private-route password=first second"
    cleaned = redact_monitor(text)
    assert all(value not in cleaned for value in ("pypi", "debug", "private-route", "first", "second"))
    assert "ERROR" in cleaned
    assert "private-hook" not in redact("https://open.feishu.cn/open-apis/bot/v2/hook/private-hook")


def test_handles_maximum_ci_input_without_truncating_final_evidence():
    original = ("a" * 1_999_960) + "\napi_key=sample\nFAIL 502"
    assert redact(original) == ("a" * 1_999_960) + "\napi_key=***\nFAIL 502"
