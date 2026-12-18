"""A read refused by validation over HTTP names the field an unknown key meant, as a
served read and a refused write do."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.settings import settings


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(settings, "auth_required", False)
    import server.transport.http as http

    monkeypatch.setattr(http, "emit_agent_event", lambda **kw: None)
    app = FastAPI()
    http.attach(app)
    return TestClient(app, raise_server_exceptions=False)


def test_a_refused_read_names_the_field_a_key_meant(client: TestClient) -> None:
    """Fails when `memory.get` with `key` answers only that `memory_key` is required."""
    r = client.post("/v1/memory.get", json={"org": "o", "namespace": "n", "key": "k"})
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "VALIDATION_FAILED"
    assert detail["message"] == "Input validation failed; did you mean 'memory_key' for 'key'?"
    assert detail["did_you_mean"] == {"key": "memory_key"}
    assert detail["ignored_args"] == ["key"]
    assert detail["errors"][0]["loc"] == ["memory_key"]


def test_a_refusal_with_no_unknown_key_is_unchanged(client: TestClient) -> None:
    """Fails when a body with no unknown key gains a guess or an empty list."""
    r = client.post("/v1/memory.get", json={"org": "o", "namespace": "n"})
    detail = r.json()["detail"]
    assert detail["message"] == "Input validation failed"
    assert "did_you_mean" not in detail and "ignored_args" not in detail
