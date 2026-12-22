"""An audience outside the op endpoint: a route that cannot keep its answer to it refuses
an audience-bound token (`aud_principal`) and an `X-Loom-Audience` header 403
`audience_unsupported` once the token is verified, counted once; MCP refuses a request
that sends the header, and an audience-bound token on its prompts, resources and
`loom_activate`, before anything is rendered; MCP's startup instructions leave the
caller's profile out for such a token. A bot that must name an audience is refused the
same way on the one such route that serves content, and gets every primer surface
without its profile, recording no profile read."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException, Request

from server.auth import bearer
from server.auth.jwt import AuthInfo, TokenError
from server.transport import mcp
from tests.unit.principals import principal


@pytest.fixture
def refusals(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from server.observability.metrics import auth_refusal_reason

    counted: list[str] = []

    def record(error: Any, *, transport: str, surface: str = "other", n: int = 1) -> None:
        counted.append(auth_refusal_reason(error))

    monkeypatch.setattr(bearer, "record_auth_refusal", record)
    monkeypatch.setattr("server.observability.metrics.record_auth_refusal", record)
    return counted


def _serving(monkeypatch: pytest.MonkeyPatch, auth: AuthInfo) -> None:
    async def verify(token: str, **_: Any) -> AuthInfo:
        return auth

    monkeypatch.setattr(bearer, "verify_bearer", verify)


def _request(**headers: str) -> Request:
    sent = [(name.replace("_", "-").encode(), value.encode()) for name, value in headers.items()]
    return Request({"type": "http", "method": "GET", "headers": sent})


async def test_a_route_that_cannot_keep_to_the_audience_refuses_the_token(
    monkeypatch: pytest.MonkeyPatch, refusals: list[str]
) -> None:
    _serving(monkeypatch, principal("viewer", aud_principal="group:g"))
    with pytest.raises(HTTPException) as refused:
        await bearer.verify_bearer_header("Bearer t")
    assert refused.value.status_code == 403
    assert refused.value.detail["reason"] == "audience_unsupported"
    assert refusals == ["audience_unsupported"]


async def test_a_route_that_keeps_to_it_and_a_plain_token_pass(
    monkeypatch: pytest.MonkeyPatch, refusals: list[str]
) -> None:
    bound = principal("viewer", aud_principal="group:g")
    _serving(monkeypatch, bound)
    assert await bearer.verify_bearer_header("Bearer t", audience="route") is bound
    plain = principal("viewer")
    _serving(monkeypatch, plain)
    assert await bearer.verify_bearer_header("Bearer t") is plain
    assert refusals == []


@pytest.mark.parametrize("token", [{"authorization": "Bearer t"}, {}])
async def test_a_route_that_cannot_keep_to_the_audience_refuses_the_header(
    monkeypatch: pytest.MonkeyPatch, refusals: list[str], token: dict[str, str]
) -> None:
    """With a plain token or none (a deployment with sign-in off), the header refuses."""
    _serving(monkeypatch, principal("viewer"))
    with pytest.raises(HTTPException) as refused:
        await bearer.verify_request_bearer(_request(**token, x_loom_audience="group:g"))
    assert refused.value.status_code == 403
    assert refused.value.detail["reason"] == "audience_unsupported"
    assert refusals == ["audience_unsupported"]


async def test_a_blank_header_and_a_token_the_route_refuses_are_answered_as_without_one(
    monkeypatch: pytest.MonkeyPatch, refusals: list[str]
) -> None:
    """A blank header names no audience; a bad token sent with one is refused 401 first,
    as on a route that reads no header."""
    plain = principal("viewer")
    _serving(monkeypatch, plain)
    blank = _request(authorization="Bearer t", x_loom_audience=" ")
    assert await bearer.verify_request_bearer(blank) is plain
    assert refusals == []

    async def invalid(token: str, **_: Any) -> AuthInfo:
        raise bearer.refused_token(TokenError("token expired", reason="expired"))

    monkeypatch.setattr(bearer, "verify_bearer", invalid)
    with pytest.raises(HTTPException) as refused:
        await bearer.verify_request_bearer(
            _request(authorization="Bearer t", x_loom_audience="group:g")
        )
    assert refused.value.status_code == 401


async def test_mcp_refuses_a_request_that_sends_the_header(
    monkeypatch: pytest.MonkeyPatch, refusals: list[str]
) -> None:
    """Before any message is dispatched; the same request without the header is."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    dispatched: list[Any] = []

    async def verified(_request: Any) -> AuthInfo:
        return principal("viewer")

    async def dispatch(payload: Any, **_: Any) -> dict[str, Any]:
        dispatched.append(payload)
        return {"jsonrpc": "2.0", "id": payload["id"], "result": {}}

    monkeypatch.setattr(mcp, "_verify_bearer", verified)
    monkeypatch.setattr(mcp, "_gate_and_observe", dispatch)
    app = FastAPI()
    mcp.attach(app)
    call = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "loom_search"}}
    with TestClient(app) as client:
        refused = client.post("/mcp", json=call, headers={"X-Loom-Audience": "group:g"})
        assert dispatched == []
        served = client.post("/mcp", json=call)
    assert refused.status_code == 403
    error = refused.json()["error"]
    assert (refused.json()["id"], error["data"]["reason"]) == (7, "audience_unsupported")
    assert "X-Loom-Audience" in error["message"]
    assert refusals == ["audience_unsupported"]
    assert served.status_code == 200 and dispatched == [call], "the control"


async def test_mcp_refuses_a_session_end_that_sends_the_header(
    monkeypatch: pytest.MonkeyPatch, refusals: list[str]
) -> None:
    """Before the session's run is read; the same request without the header closes it."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from server.transport import gates

    closed: list[str] = []

    async def verified(_request: Any) -> AuthInfo:
        return principal("viewer")

    async def close(session_id: str, *_: Any) -> bool:
        closed.append(session_id)
        return True

    monkeypatch.setattr(mcp, "_verify_bearer", verified)
    monkeypatch.setattr(gates, "session_end_rate_limit", lambda *_: None)
    monkeypatch.setattr("server.transport.mcp_runs.close_session", close)
    app = FastAPI()
    mcp.attach(app)
    session = {"Mcp-Session-Id": "s-1"}
    with TestClient(app) as client:
        refused = client.delete("/mcp", headers={**session, "X-Loom-Audience": "group:g"})
        assert closed == []
        served = client.delete("/mcp", headers=session)
    assert refused.status_code == 403
    assert refused.json()["error"]["data"]["reason"] == "audience_unsupported"
    assert refusals == ["audience_unsupported"]
    assert served.status_code == 200 and closed == ["s-1"], "the control"


async def test_a_bot_that_must_name_an_audience_is_refused_only_where_content_is_served(
    monkeypatch: pytest.MonkeyPatch, refusals: list[str]
) -> None:
    """Fails when the watch stream serves task content to a bot that must name an
    audience, which that route cannot take, or when a route that answers no content (an
    upload, `/v1/me/*`) refuses the bot."""
    from server.auth.bot_flags import BotFlags
    from server.tasks.app import watch_routes

    flagged = principal("viewer", bot_flags=BotFlags(require_audience=True))
    _serving(monkeypatch, flagged)
    request = SimpleNamespace(headers={"Authorization": "Bearer t"})
    with pytest.raises(HTTPException) as refused:
        await watch_routes._bearer_auth(request)  # type: ignore[arg-type]
    assert refused.value.status_code == 403
    detail = refused.value.detail
    assert detail["reason"] == "audience_unsupported"
    assert detail["message"].startswith("this bot must name an audience on content reads")
    assert refusals == ["audience_unsupported"]
    assert await bearer.verify_bearer_header("Bearer t") is flagged
    assert await bearer.verify_bearer_header("Bearer t", audience="route") is flagged
    unflagged = principal("viewer")
    _serving(monkeypatch, unflagged)
    assert await bearer.verify_bearer_header("Bearer t", serves_content=True) is unflagged
    assert refusals == ["audience_unsupported"]


@pytest.mark.parametrize("method", ["prompts/get", "resources/read"])
async def test_mcp_prompts_and_resources_refuse_the_token_before_rendering(
    monkeypatch: pytest.MonkeyPatch, refusals: list[str], method: str
) -> None:
    async def rendered(*_: Any, **__: Any) -> dict[str, Any]:
        raise AssertionError("nothing is rendered for an audience-bound token")

    monkeypatch.setattr(mcp, "_get_prompt", rendered)
    monkeypatch.setattr(mcp, "_read_resource", rendered)
    monkeypatch.setattr(mcp.mcp_skills, "answer", lambda *_: None)
    request = {"jsonrpc": "2.0", "id": 1, "method": method, "params": {"name": "x", "uri": "x"}}
    answer = await mcp._dispatch_request(request, principal("viewer", aud_principal="group:g"))
    assert answer is not None and answer["error"]["data"]["reason"] == "audience_unsupported"
    assert refusals == ["audience_unsupported"]


@pytest.fixture
def primer_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A caller with a default workspace whose profile renders `PROFILE`; yields each
    profile render, `initialize` profile-read row and primer event's op, in order."""
    from types import SimpleNamespace

    from server.transport import mcp_primer

    reads: list[str] = []

    async def defaults(*_: Any, **__: Any) -> dict[str, str]:
        return {"org": "acme", "namespace": "notes", "agent": "a"}

    async def render(_input: Any) -> Any:
        reads.append("render")
        return SimpleNamespace(section_count=1, rendered="PROFILE")

    async def nothing(*_: Any, **__: Any) -> Any:
        return ""

    async def row(*_: Any, **__: Any) -> None:
        reads.append("row")

    monkeypatch.setattr(mcp_primer, "_caller_defaults", defaults)
    monkeypatch.setattr("server.memory.app.profile.handle_profile_render", render)
    monkeypatch.setattr("server.identity.app.namespace_classification.is_restricted", nothing)
    monkeypatch.setattr(mcp_primer, "_mentor_line", nothing)
    monkeypatch.setattr(mcp_primer, "_caller_default_context", nothing)
    monkeypatch.setattr(mcp, "_emit_initialize_event", row)
    monkeypatch.setattr(mcp_primer, "_emit_mcp_event", lambda **kw: reads.append(kw["op_name"]))
    return reads


@pytest.mark.parametrize("method", ["initialize", "server/discover"])
async def test_mcp_startup_instructions_leave_the_profile_out_for_the_token(
    primer_reads: list[str], method: str
) -> None:
    """The handshake still answers, with the routing and without the caller's profile,
    which the audience may not read; it renders none and records no profile read."""
    request = {"jsonrpc": "2.0", "id": 1, "method": method, "params": {}}
    bound = await mcp._dispatch_request(request, principal("viewer", aud_principal="group:g"))
    assert bound is not None and "Loom" in bound["result"]["instructions"]
    assert "PROFILE" not in bound["result"]["instructions"]
    assert primer_reads == []
    plain = await mcp._dispatch_request(request, principal("viewer"))
    assert plain is not None and "PROFILE" in plain["result"]["instructions"], "the control"
    # `initialize` records the profile read; `server/discover` records none.
    assert primer_reads == (["render", "row"] if method == "initialize" else ["render"])


@pytest.mark.parametrize("method", ["initialize", "server/discover", "resources/read"])
async def test_mcp_primer_serves_a_bot_that_must_name_an_audience_without_its_profile(
    primer_reads: list[str], refusals: list[str], method: str
) -> None:
    """Fails when a bot that must name an audience is refused the primer's routing, or
    gets its own profile in it: the render reads for the bot alone, and the bot's model
    may quote it to the audience it answers."""
    from server.auth.bot_flags import BotFlags
    from server.transport.mcp_config import _LOOM_PRIMER_RESOURCE_URI

    params = {"uri": _LOOM_PRIMER_RESOURCE_URI} if method == "resources/read" else {}
    request = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    flagged = principal("viewer", bot_flags=BotFlags(require_audience=True))
    answer = await mcp._dispatch_request(request, flagged)
    assert answer is not None and "error" not in answer, answer
    result = answer["result"]
    text = result["contents"][0]["text"] if method == "resources/read" else result["instructions"]
    assert "Loom" in text and "PROFILE" not in text
    assert primer_reads == [] and refusals == []
    plain = await mcp._dispatch_request(request, principal("viewer"))
    assert plain is not None and "PROFILE" in json.dumps(plain["result"]), "the control"


async def test_mcp_loom_activate_records_no_profile_read_for_a_bot_that_must_name_an_audience(
    primer_reads: list[str],
) -> None:
    """Fails when `loom_activate` serves a bot that must name an audience its profile,
    records the `loom_activate` row the Profile page counts as a profile read for a
    primer that inlines none, or records no row, which leaves the call out of cost and
    audit."""
    from server.auth.bot_flags import BotFlags
    from server.memory.app.profile import PROFILE_READ_OPERATIONS
    from server.transport.mcp_primer import ACTIVATE_WITHOUT_PROFILE_OP

    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "loom_activate"},
    }
    flagged = principal("viewer", bot_flags=BotFlags(require_audience=True))
    answer = await mcp._dispatch_request(request, flagged)
    assert answer is not None and answer["result"]["isError"] is False, answer
    primer = answer["result"]["structuredContent"]["primer"]
    assert "Loom" in primer and "PROFILE" not in primer
    assert primer_reads == [ACTIVATE_WITHOUT_PROFILE_OP]
    assert ACTIVATE_WITHOUT_PROFILE_OP not in PROFILE_READ_OPERATIONS
    plain = await mcp._dispatch_request(request, principal("viewer"))
    assert plain is not None and "PROFILE" in plain["result"]["structuredContent"]["primer"]
    assert primer_reads[1:] == ["render", "loom_activate"], "the control"


async def test_mcp_loom_activate_refuses_the_token_before_rendering(
    monkeypatch: pytest.MonkeyPatch, refusals: list[str]
) -> None:
    from server.transport import mcp_call

    async def rendered(*_: Any, **__: Any) -> str:
        raise AssertionError("no primer is rendered for an audience-bound token")

    monkeypatch.setattr(mcp_call, "_render_primer_and_emit", rendered)
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "loom_activate"},
    }
    answer = await mcp._dispatch_request(request, principal("viewer", aud_principal="group:g"))
    assert answer is not None and answer["result"]["isError"] is True
    said = answer["result"]["structuredContent"]
    assert (said["status"], said["reason"]) == (403, "audience_unsupported")
    assert refusals == ["audience_unsupported"]
