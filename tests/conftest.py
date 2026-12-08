import pytest
from fastapi.testclient import TestClient


@pytest.fixture(autouse=True)
def loopback_test_client(monkeypatch):
    # The local server validates both the HTTP Host and ASGI peer IP. Mirror a
    # real loopback connection rather than trusting Starlette's synthetic names.
    original = TestClient.__init__

    def local_client(self, app, *args, **kwargs):
        if not args:
            kwargs.setdefault("base_url", "http://127.0.0.1")
        kwargs.setdefault("client", ("127.0.0.1", 50000))
        original(self, app, *args, **kwargs)

    monkeypatch.setattr(TestClient, "__init__", local_client)
