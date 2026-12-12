"""The request's repository (`X-Loom-Repo: repo:<10 hex>`) and coding-agent client
(`X-Loom-Client`), parsed and published by both transports for the serving paths that
leave out what the repository's instruction file already carries."""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import server.auth.bearer as bearer_mod
from server.auth.jwt import AuthInfo
from server.memory.domain.request_repo import (
    current_request_client,
    current_request_repo,
    parse_request_client,
    parse_request_repo,
    set_request_repo,
    without_request_repo,
)
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit.ch_fake import RecordingCH

HEADERS = {"X-Loom-Repo": "repo:0123456789", "X-Loom-Client": "Codex"}


def test_parse_accepts_repo_tag() -> None:
    assert parse_request_repo("repo:0123456789") == "0123456789"
    assert parse_request_repo("  repo:abcdef0123 ") == "abcdef0123"


@pytest.mark.parametrize(
    "value",
    [None, "", "repo:XYZ", "repo:012345678", "repo:0123456789a", "0123456789", "repo:ABCDEF0123"],
)
def test_parse_rejects_malformed(value: object) -> None:
    assert parse_request_repo(value) == ""


def test_client_header_parsed() -> None:
    assert parse_request_client("claude-code") == "claude-code"
    assert parse_request_client(" Codex ") == "codex"
    for other in (None, "", "cursor", "claude"):
        assert parse_request_client(other) == ""


async def test_without_request_repo_names_none_inside_and_restores_after() -> None:
    set_request_repo("repo:0123456789")
    with without_request_repo():
        assert current_request_repo() == ""
    assert current_request_repo() == "0123456789"


def test_http_publishes_both_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    """An op served over HTTP reads the request's repository and client in its handler."""
    from server.transport import http as http_mod

    seen: list[tuple[str, str]] = []

    async def handler(inp: Any) -> Any:
        seen.append((current_request_repo(), current_request_client()))
        raise RuntimeError("the probe answers nothing")

    op = dataclasses.replace(OPERATIONS_BY_NAME["memory.get"], handler=handler)
    token = AuthInfo(
        subject="sa:alice",
        org="o",
        namespaces=("alice",),
        roles=(Role.VIEWER,),
        is_service_account=True,
    )

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr("server.transport.gates.admitted", _noop)
    monkeypatch.setattr("server.auth.personal_namespace.ensure_personal_namespace_cached", _noop)
    monkeypatch.setattr("server.knowledge.app.session_admission.require", _noop)
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(settings, "identity_provider", "", raising=False)
    monkeypatch.setattr(bearer_mod, "authenticate_token", AsyncMock(return_value=token))
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", [op])
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
    RecordingCH(strict=False).install(monkeypatch)
    app = FastAPI()
    app.include_router(http_mod.build_router())
    client = TestClient(app, raise_server_exceptions=False)
    body = {"org": "o", "namespace": "alice", "agent": "a", "memory_key": "k"}

    for headers in (HEADERS, {"X-Loom-Repo": "repo:XYZ", "X-Loom-Client": "cursor"}, {}):
        client.post("/v1/memory.get", json=body, headers={"Authorization": "Bearer t", **headers})
    assert seen == [("0123456789", "codex"), ("", ""), ("", "")]


async def test_mcp_publishes_both_headers() -> None:
    """The MCP transport reads both headers where it reads the bearer, before any
    `tools/call` of the request runs."""
    from server.transport.mcp_auth import _verify_bearer

    request = SimpleNamespace(headers={k.lower(): v for k, v in HEADERS.items()})
    assert await _verify_bearer(request) is None  # no bearer: nothing to verify
    assert (current_request_repo(), current_request_client()) == ("0123456789", "codex")
    await _verify_bearer(SimpleNamespace(headers={}))
    assert (current_request_repo(), current_request_client()) == ("", "")
