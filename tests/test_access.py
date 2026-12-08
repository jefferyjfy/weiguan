import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

from guanwei.security.access import AccessMiddleware, current_principal, load_access


TOKEN = "x" * 32


@pytest.fixture
def configured(tmp_path, monkeypatch):
    path = tmp_path / "users.json"
    path.write_text(json.dumps({"users": {
        "alice": {"view": ["orders"], "claim": ["billing"], "knowledge": True},
        "bob": {"view": ["*"]},
    }}), encoding="utf-8")
    monkeypatch.setenv("GUANWEI_ACCESS_CONFIG", str(path))
    monkeypatch.setenv("GUANWEI_PROXY_TOKEN", TOKEN)
    return path


def application(policy):
    app = FastAPI()
    if policy is not None:
        app.state.access_policy = policy
    app.add_middleware(AccessMiddleware)

    @app.get("/knowledge/search")
    @app.get("/who")
    @app.post("/who")
    def who(request: Request):
        person = current_principal()
        assert person == request.state.principal
        return {"subject": person.subject}

    @app.get("/tasks/t/events")
    def stream():
        async def identity():
            yield current_principal().subject
        return StreamingResponse(identity(), media_type="text/event-stream")

    return app


def gateway(subject):
    return {"X-Forwarded-User": subject, "X-Guanwei-Proxy-Token": TOKEN}


def test_acl_modes_and_streaming_context(configured):
    policy = load_access()
    alice = policy.users["alice"]
    assert alice.can_view("orders") and not alice.can_claim("orders")
    assert alice.can_claim("billing") and alice.can_view("billing")
    assert not alice.can_view("all") and not alice.local
    with TestClient(application(policy)) as client:
        assert client.get("/who").status_code == 401
        assert client.get("/tasks/t/events").status_code == 401
        private = client.get("/knowledge/search", headers=gateway("alice"))
        assert private.status_code == 200 and private.headers["Cache-Control"] == "no-store"
        assert client.get("/knowledge/search", headers=gateway("bob")).status_code == 403
        assert policy.users["bob"].can_view("all") and not policy.users["bob"].can_claim("orders")

        def fetch(name):
            return client.get("/tasks/t/events", headers=gateway(name)).text

        with ThreadPoolExecutor(max_workers=4) as pool:
            assert list(pool.map(fetch, ["alice", "bob"] * 4)) == ["alice", "bob"] * 4
    assert current_principal().local


@pytest.mark.parametrize("headers,status", [
    ({"X-Forwarded-User": "alice"}, 401),
    ({"X-Forwarded-User": "alice", "X-Guanwei-Proxy-Token": "wrong"}, 401),
    (gateway("unknown"), 403),
    ([("X-Guanwei-Proxy-Token", TOKEN), ("X-Forwarded-User", "alice"), ("X-Forwarded-User", "bob")], 401),
    ([("X-Guanwei-Proxy-Token", TOKEN)] * 2 + [("X-Forwarded-User", "alice")], 401),
])
def test_gateway_rejects_ambiguous_or_unverified_identity(configured, headers, status):
    with TestClient(application(load_access())) as client:
        response = client.get("/who", headers=headers)
    assert response.status_code == status
    assert response.headers["X-Guanwei-Service"] == "guanwei" and TOKEN not in response.text


def test_local_transport_and_origin_checks(monkeypatch):
    monkeypatch.delenv("GUANWEI_ACCESS_CONFIG", raising=False)
    monkeypatch.delenv("GUANWEI_PROXY_TOKEN", raising=False)
    app = application(load_access())
    with TestClient(app) as client:
        assert client.get("/who").json() == {"subject": "local"}
        assert client.get("/who", headers={"Host": "[::1]:8000"}).status_code == 200
        assert client.get("/who", headers={"Host": "external.example"}).status_code == 403
        assert client.get("/who", headers={"Forwarded": "for=127.0.0.1"}).status_code == 403
        assert client.get("/who", headers=gateway("alice")).status_code == 403
        assert client.post("/who", headers={"Origin": "https://external.example"}).status_code == 403
        assert client.post("/who", headers={"Origin": "http://127.0.0.1"}).status_code == 200
    with TestClient(app, client=("192.0.2.1", 1234)) as client:
        assert client.get("/who").status_code == 403
    with TestClient(application(None)) as client:
        assert client.get("/who").status_code == 503


@pytest.mark.parametrize("raw", [
    '{"users":{"alice":{},"alice":{}}}', '{"users":{"alice":{"view":[],"view":["*"]}}}',
    '{"users":{"alice":{"view":["x","x"]}}}', '{"users":{"alice":{"knowledge":"false"}}}',
    '{"users":{"local":{}}}', '{"users":{"system:internal":{}}}', '{"users":{"monitor:a":{}}}',
    '{"users":{"alice":{"views":["orders"]}}}', '{"users":{"alice,bob":{}}}',
])
def test_config_rejects_invalid_and_reserved_identities(configured, raw):
    configured.write_text(raw, encoding="utf-8")
    with pytest.raises(ValueError, match="权限配置"):
        load_access()


def test_incomplete_policy_never_downgrades_to_local(configured, monkeypatch):
    monkeypatch.setenv("GUANWEI_PROXY_TOKEN", "short")
    with pytest.raises(ValueError, match="32"):
        load_access()
    monkeypatch.delenv("GUANWEI_ACCESS_CONFIG")
    with pytest.raises(ValueError, match="GUANWEI_ACCESS_CONFIG"):
        load_access()
