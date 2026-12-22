"""One read for an audience over each surface a client reads through, against a live
server that requires a bearer: raw HTTP by field and by header, MCP, the Python SDK's
`Agent(audience=...)` and `loom call --audience` serve the same collections and echo the
same audience. `loom_search` says in its text who the answer was kept for. A bot
registered to require an audience is refused a content read that names none, over HTTP
and MCP alike, before anything is read.

The org is `_audience_world`'s: the caller `ana` reads the collections K, S, P and J; the
group `g` reads K, and everyone reads P.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import httpx
import pytest

from tests.integration._audience_world import PHRASE, World, audience_world


@pytest.fixture(scope="module", autouse=True)
def _server_requires_a_bearer(control_plane_url: str) -> None:
    r = httpx.get(f"{control_plane_url}/v1/me/service_accounts", timeout=10.0)
    assert r.status_code == 401, (
        f"a call without a bearer got {r.status_code}: run this file against a server "
        "with LOOM_AUTH_REQUIRED=true"
    )


@pytest.fixture
def world(control_plane_url: str, mint_test_token: Any, ch_client: Any) -> World:
    return audience_world(control_plane_url, mint_test_token, ch_client)


def _body(world: World) -> dict[str, Any]:
    return {
        "org": world.org,
        "namespace": world.k,
        "namespace_scope": "all_mine",
        "query": PHRASE,
        "top_k": 50,
    }


def _served(world: World, answer: Any) -> set[str]:
    """The collections the answer names, or whose word it holds: a lean MCP hit may
    carry its collection and address without its text."""
    text = json.dumps(answer)
    return {ns for ns, word in world.words.items() if word in text or ns in text}


def _mcp(world: World, token: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }
    answered = httpx.post(
        f"{world.base}/mcp?toolset=all",
        json=call,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        timeout=60,
    )
    assert answered.status_code == 200 and "error" not in answered.json(), answered.text[:400]
    return dict(answered.json()["result"])


def test_every_surface_serves_the_same_read_for_the_audience(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a surface drops the audience, reads it otherwise, or answers without
    the echo that tells a read kept to the audience from one kept to the caller."""
    from loom import Agent, cli

    audience = f"group:{world.group}"
    body = _body(world)
    answers: dict[str, Any] = {}
    field = world.post("knowledge.search", body, audience=audience)
    header = world.post("knowledge.search", body, header=audience)
    for name, r in (("field", field), ("header", header)):
        assert r.status_code == 200, f"{name}: {r.text[:400]}"
        answers[name] = r.json()
    mcp = _mcp(
        world,
        world.token,
        "loom_op",
        {"op": "knowledge.search", "arguments": {**body, "audience": audience}},
    )
    assert mcp["isError"] is False, mcp
    answers["mcp"] = mcp["structuredContent"]

    async def sdk() -> dict[str, Any]:
        async with Agent(
            world.org, world.k, "a", base_url=world.base, api_key=world.token, audience=audience
        ) as a:
            return await a.call("knowledge.search", body)

    answers["sdk"] = asyncio.run(sdk())
    monkeypatch.setenv("LOOM_API_KEY", world.token)
    monkeypatch.delenv("LOOM_PROFILE", raising=False)
    capsys.readouterr()
    argv = ["call", "knowledge.search", "--data", json.dumps(body), "--server", world.base]
    code = cli.main([*argv, "--audience", audience])
    out, err = capsys.readouterr()
    assert code == 0, err
    answers["cli"] = json.loads(out)

    for name, answer in answers.items():
        assert answer.get("audience") == audience, name
        assert _served(world, answer) == {world.k, world.p}, name


def test_loom_search_says_who_its_answer_was_kept_for(world: World) -> None:
    audience = f"group:{world.group}"
    result = _mcp(world, world.token, "loom_search", {"query": PHRASE, "audience": audience})
    assert result["isError"] is False, result
    assert result["structuredContent"]["audience"] == audience
    text = "\n".join(block["text"] for block in result["content"] if block["type"] == "text")
    assert f"audience: {audience}" in text.splitlines()


def test_a_bot_that_must_name_an_audience_is_refused_without_one(world: World) -> None:
    """Fails when a bot registered to require an audience is served a content read kept
    to no audience over either transport, or refused one that names an audience."""
    from server.auth.jwt import mint_token

    token = mint_token(
        subject=f"sa:audience-{uuid.uuid4().hex[:6]}",
        org=world.org,
        namespaces=[world.p],
        roles=["viewer"],
        ttl_seconds=600,
        bot_flags={"require_audience": True},
    )
    body = {"org": world.org, "namespace": world.p, "query": PHRASE}
    bare = world.post("search.query", body, token=token)
    assert bare.status_code == 400, bare.text[:400]
    detail = bare.json()["detail"]
    assert (detail["code"], detail["reason"], detail["field"]) == (
        "VALIDATION_FAILED",
        "audience_required",
        "audience",
    )
    assert world.words[world.p] not in bare.text
    named = world.post("search.query", body, header="everyone", token=token)
    assert "audience_required" not in named.text, named.text[:400]
    mcp = _mcp(world, token, "loom_op", {"op": "search.query", "arguments": body})
    assert mcp["isError"] is True
    assert mcp["structuredContent"]["reason"] == "audience_required", mcp
