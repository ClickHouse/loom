"""One read for an audience over each surface a client reads through, against a live
server that requires a bearer: raw HTTP by field and by header, MCP, the Python SDK's
`Agent(audience=...)`, `loom call --audience` and the TypeScript SDK's
`LoomClient({ audience })` serve the same collections, echo the same audience and count
the same `coverage.withheld.audience`. `loom_search` says in its text who the answer was
kept for, and the SDK's toolset helper sends the Agent's audience as the argument MCP
takes. A bot registered to require an audience is refused a call that answers content
and names none, over HTTP, MCP and the toolset helper alike, before anything is read, and
served one that names an audience.

The org is `_audience_world`'s: the caller `ana` reads the collections K, S, P and J; the
group `g` reads K, and everyone reads P.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.integration._audience_world import PHRASE, World, audience_world
from tests.integration._resources import auth_on_sync

# The TypeScript SDK, whose live audience case (`test/integ/audience.test.ts`) answers
# one call through `LoomClient({ audience })`.
TS_SDK = Path(__file__).resolve().parents[2] / "sdk" / "typescript"


@pytest.fixture(scope="module", autouse=True)
def _server_requires_a_bearer(control_plane_url: str) -> None:
    """A server that admits a call without a bearer answers every caller alike, so the
    file skips there (the numbered integration parts run with auth off)."""
    if not auth_on_sync(control_plane_url):
        pytest.skip("the server admits a call without a bearer: run with LOOM_AUTH_REQUIRED=true")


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


def _withheld(answer: Any) -> Any:
    """What the answer's coverage counts as withheld for the audience."""
    return ((answer.get("coverage") or {}).get("withheld") or {}).get("audience")


def _same_read(world: World, audience: str, answers: dict[str, Any]) -> None:
    """Every answer echoes `audience`, serves the collections both ana and the group read,
    and counts what the audience withheld as the field's answer does."""
    withheld = _withheld(answers["field"])
    for name, answer in answers.items():
        assert answer.get("audience") == audience, name
        assert _served(world, answer) == {world.k, world.p}, name
        assert _withheld(answer) == withheld, name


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

    _same_read(world, audience, answers)


def test_the_typescript_sdk_serves_the_same_read_for_the_audience(
    world: World, tmp_path: Path
) -> None:
    """Fails when `LoomClient({ audience })` drops the audience, or answers the read
    otherwise than the op endpoint does for it. It runs the SDK's live audience case, which
    needs the SDK's dependencies."""
    if not (TS_SDK / "node_modules" / ".bin" / "vitest").exists():
        pytest.skip("install the TypeScript SDK's dependencies: npm --prefix sdk/typescript ci")
    audience = f"group:{world.group}"
    body = _body(world)
    out = tmp_path / "answer.json"
    subprocess.run(
        ["npm", "--prefix", str(TS_SDK), "run", "test:integ", "--", "test/integ/audience.test.ts"],
        env={
            **os.environ,
            "LOOM_BASE_URL": world.base,
            "LOOM_API_KEY": world.token,
            "LOOM_AUDIENCE": audience,
            "LOOM_AUDIENCE_OP": "knowledge.search",
            "LOOM_AUDIENCE_BODY": json.dumps(body),
            "LOOM_AUDIENCE_OUT": str(out),
        },
        check=True,
        timeout=300,
    )
    field = world.post("knowledge.search", body, audience=audience)
    assert field.status_code == 200, field.text[:400]
    _same_read(world, audience, {"field": field.json(), "typescript": json.loads(out.read_text())})


def test_loom_search_says_who_its_answer_was_kept_for(world: World) -> None:
    audience = f"group:{world.group}"
    result = _mcp(world, world.token, "loom_search", {"query": PHRASE, "audience": audience})
    assert result["isError"] is False, result
    assert result["structuredContent"]["audience"] == audience
    text = "\n".join(block["text"] for block in result["content"] if block["type"] == "text")
    assert f"audience: {audience}" in text.splitlines()


def test_a_bot_that_must_name_an_audience_is_refused_without_one(world: World) -> None:
    """Fails when a bot registered to require an audience is served a content read kept
    to no audience over either transport, or is not served one that names an audience."""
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
    assert named.status_code == 200, named.text[:400]
    assert named.json()["audience"] == "everyone"
    mcp = _mcp(world, token, "loom_op", {"op": "search.query", "arguments": body})
    assert mcp["isError"] is True
    assert mcp["structuredContent"]["reason"] == "audience_required", mcp


def _searched(world: World, token: str, namespace: str, audience: str, **kw: Any) -> str:
    """`loom_search` for the phrase through `agent.tools(toolset="context")`, run as an
    Agent of `token` in `namespace` whose audience is `audience`: the text the helper
    returns."""
    from loom import Agent

    async def search() -> str:
        async with (
            Agent(
                world.org, namespace, "a", base_url=world.base, api_key=token, audience=audience
            ) as agent,
            agent.tools(toolset="context", **kw) as tools,
        ):
            return await tools.execute("loom_search", {"query": PHRASE})

    return asyncio.run(search())


def test_the_sdk_toolset_helper_reads_for_the_agents_audience(world: World) -> None:
    """Fails when `agent.tools(toolset=...)` drops the Agent's audience, which MCP takes as
    a tool call's argument alone, so the search reads for `ana` and serves collections
    the group does not read; the helper raises when the answer does not echo it."""
    audience = f"group:{world.group}"
    text = _searched(world, world.token, world.k, audience)
    assert f"audience: {audience}" in text.splitlines()
    assert world.words[world.s] not in text and world.words[world.j] not in text


def test_a_bot_that_must_name_an_audience_is_refused_through_the_toolset_helper(
    world: World,
) -> None:
    """Fails when the toolset helper of a bot registered to require an audience is served a
    content read with no audience, or is not served one under the Agent's audience."""
    from loom.errors import ValidationError

    from server.auth.jwt import mint_token

    token = mint_token(
        subject=f"sa:audience-{uuid.uuid4().hex[:6]}",
        org=world.org,
        namespaces=[world.p],
        roles=["viewer"],
        ttl_seconds=600,
        bot_flags={"require_audience": True},
    )
    with pytest.raises(ValidationError) as refused:
        _searched(world, token, world.p, "", raise_errors=True)
    assert refused.value.detail["reason"] == "audience_required"
    assert "audience: everyone" in _searched(world, token, world.p, "everyone").splitlines()
