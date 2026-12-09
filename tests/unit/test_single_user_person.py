"""Who acts on a single-user server only this machine reaches
(`server.auth.single_user`): the one user, `you`, for a call without a token; and for a
decision, only when the call came over the HTTP op transport from a loopback peer. Every
other server, peer and transport answers no one, so the ops that need a person refuse
as before."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.auth.single_user import (
    acting_subject,
    bind_http_peer,
    reachable_only_locally,
    single_user_person,
    single_user_subject,
)
from server.memory.app.provenance import acting_actor, deciding_actor, writer_actor
from server.operations.registry import ALL_OPERATIONS
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.principals import acting_as, principal
from tests.unit.single_user import NOT_LOCAL, NOT_THE_USER, from_peer, serve


@pytest.mark.parametrize(
    ("bind_host", "public_base_url", "local"),
    [
        ("127.0.0.1", "", True),
        ("localhost", "", True),
        ("::1", "http://127.0.0.1:7777", True),
        ("127.0.0.1", "http://localhost:7777", True),
        ("0.0.0.0", "", False),
        ("10.0.0.7", "https://loom.example", False),
        # A tunnel or proxy that publishes the loopback port under another name.
        ("127.0.0.1", "https://loom.example", False),
        ("127.0.0.1", "https://abc.ngrok.app", False),
    ],
)
def test_reachable_only_locally(
    monkeypatch: pytest.MonkeyPatch, bind_host: str, public_base_url: str, local: bool
) -> None:
    """Fails when a bind or a public address others can reach counts as local."""
    monkeypatch.setattr(settings, "bind_host", bind_host)
    monkeypatch.setattr(settings, "public_base_url", public_base_url)
    assert reachable_only_locally() is local


@pytest.mark.parametrize(
    ("trusted_proxies", "local"),
    [
        ("127.0.0.1", True),
        ("", True),
        ("127.0.0.1, ::1", True),
        ("127.0.0.0/8", True),
        ("*", False),
        ("10.0.0.0/8", False),
        ("127.0.0.1,172.18.0.0/16", False),
        ("127.0.0.0/7", False),
        ("loom-proxy", False),
    ],
)
def test_a_proxy_beyond_loopback_is_not_local(
    monkeypatch: pytest.MonkeyPatch, trusted_proxies: str, local: bool
) -> None:
    """Fails when a server that applies X-Forwarded-For from a peer beyond loopback counts
    as local: that peer could name 127.0.0.1 as the client."""
    serve(monkeypatch, trusted_proxies=trusted_proxies)
    assert reachable_only_locally() is local


def test_the_local_single_user_acts_as_you(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a call without a token on a local single-user server names no one, or
    is the user's decision without the HTTP transport's loopback peer."""
    serve(monkeypatch)
    assert (single_user_subject(), acting_subject(), acting_actor()) == ("you", "you", "human:you")
    assert writer_actor() == ""  # ordinary row stamps are unchanged
    assert (single_user_person(), deciding_actor()) == ("", "")
    with from_peer("127.0.0.1"):
        assert (single_user_person(), deciding_actor()) == ("you", "human:you")
    with from_peer("::1"):
        assert single_user_person() == "you"


@pytest.mark.parametrize("posture", NOT_LOCAL)
def test_no_one_acts_on_another_server(monkeypatch: pytest.MonkeyPatch, posture: str) -> None:
    """Fails when sign-in on, a bind beyond loopback or a public address lets a call
    without a token act as the single user."""
    serve(monkeypatch, **NOT_LOCAL[posture])
    with from_peer():
        assert (single_user_subject(), single_user_person(), acting_subject()) == ("", "", "")
        assert acting_actor() == ""


@pytest.mark.parametrize("peer", NOT_THE_USER)
def test_no_decision_from_another_peer(monkeypatch: pytest.MonkeyPatch, peer: str) -> None:
    """Fails when a call from another host, or over no HTTP peer at all, decides as
    the single user. It still acts as `you` for attribution."""
    serve(monkeypatch)
    with from_peer(NOT_THE_USER[peer]):
        assert single_user_person() == ""
        assert single_user_subject() == "you"


def test_a_token_acts_as_its_own_subject(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a request with a token is taken for the single user."""
    serve(monkeypatch)
    robot = principal("admin", subject="sa:robot")
    with acting_as(robot), from_peer():
        assert (single_user_subject(), single_user_person()) == ("", "")
        assert (acting_subject(), acting_actor()) == ("sa:robot", "process:sa:robot")


_PERSON: list[str] = []


async def _record(inp: Any) -> Any:
    _PERSON.append(single_user_person())
    raise RuntimeError("recorded; the handler's answer is not under test")


@pytest.mark.parametrize(
    ("client", "person"),
    [(("127.0.0.1", 50000), "you"), (("10.0.0.7", 50000), ""), (("testclient", 50000), "")],
)
def test_the_http_transport_binds_its_peer(
    monkeypatch: pytest.MonkeyPatch, client: tuple[str, int], person: str
) -> None:
    """Fails when the HTTP op transport decides who the person is from anything but the
    peer address uvicorn saw: a Host or Origin header naming loopback does not help."""
    from server.transport import http as http_mod
    from server.transport.http import build_router

    serve(monkeypatch)
    monkeypatch.setattr(settings, "self_signup_org", "dev")
    monkeypatch.setattr(settings, "default_namespace", "local")
    ops = [dataclasses.replace(op, handler=_record) for op in ALL_OPERATIONS]
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", ops)
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
    RecordingCH(strict=False).install(monkeypatch)
    _PERSON.clear()
    app = FastAPI()
    app.include_router(build_router())
    TestClient(app, client=client, raise_server_exceptions=False).post(
        "/v1/memory.get",
        json={"memory_key": "deploy_window"},
        headers={"Host": "127.0.0.1:7777", "Origin": "http://127.0.0.1:7777"},
    )
    assert _PERSON == [person]


def test_a_forwarded_for_from_a_trusted_proxy_is_no_person(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a peer beyond loopback that uvicorn trusts as a proxy becomes the user by
    sending `X-Forwarded-For: 127.0.0.1`, as `loom serve` runs the app."""
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    from server.transport import http as http_mod
    from server.transport.http import build_router

    serve(monkeypatch, trusted_proxies="10.0.0.0/8")
    monkeypatch.setattr(settings, "self_signup_org", "dev")
    monkeypatch.setattr(settings, "default_namespace", "local")
    ops = [dataclasses.replace(op, handler=_record) for op in ALL_OPERATIONS]
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", ops)
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
    RecordingCH(strict=False).install(monkeypatch)
    _PERSON.clear()
    app = FastAPI()
    app.include_router(build_router())
    proxied = ProxyHeadersMiddleware(app, trusted_hosts=settings.trusted_proxies)
    TestClient(proxied, client=("10.0.0.7", 50000), raise_server_exceptions=False).post(
        "/v1/memory.get",
        json={"memory_key": "deploy_window"},
        headers={"Host": "127.0.0.1:7777", "X-Forwarded-For": "127.0.0.1"},
    )
    assert _PERSON == [""]


async def test_the_mcp_transport_never_decides(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when an MCP tool call made inside a loopback HTTP request (the assistant's
    in-process calls) inherits the single user's decisions."""
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import mcp_call

    serve(monkeypatch)

    async def no_defaults(auth: Any, client_name: str | None = None) -> None:
        return None

    monkeypatch.setattr(mcp_call, "_caller_defaults", no_defaults)
    bind_http_peer("127.0.0.1")
    try:
        assert single_user_person() == "you"
        await mcp_call._bind_caller_identity(
            OPERATIONS_BY_NAME["memory.verify"], {"memory_key": "k"}, None, None
        )
        assert single_user_person() == ""
    finally:
        bind_http_peer("")
