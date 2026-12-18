"""Each read parity vector's call, against a running server, gets the same answer over
HTTP, the Python SDK, `loom call` and MCP, or the same refusal (`tests/read_parity.py`).

A module fixture writes the rows the requests name into a fresh org: the memory
`parity-note`, the document `parity/runbook.md` and the run `run-parity`. Every leg reads
with a viewer token of that one namespace, and the vector's org is replaced by the
fixture's. MCP answers in its own shape, so its leg is compared with the HTTP answer after
the server's MCP shaping; an op MCP keeps off answers `OP_NOT_ON_MCP` there instead.

Skips without LOOM_BASE_URL (tests/integration/conftest.py).
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from loom import Agent, cli
from loom.errors import LoomError

from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.toolsets import _MCP_HIDDEN_OPS
from server.transport import lean_results
from tests.integration._resources import past_rate_limit_sync, unique_org
from tests.read_parity import IDENTITY, normalized, vectors

VECTORS = vectors()
NAMESPACE, AGENT = IDENTITY["namespace"], IDENTITY["agent"]
NOTE = "Deploys to the staging cluster run every Tuesday and Thursday."
RUNBOOK = f"# Release runbook\n\n{NOTE}\nRoll back with the previous image tag.\n"
_MCP_PROTOCOL = "2025-06-18"
_CLI_CODE = re.compile(r"\[([A-Z_]+)\]")

# A leg's outcome: ("answer", the answer) or ("refusal", the error code).
Outcome = tuple[str, Any]


def _mcp_op_shape(op: str) -> Callable[[dict[str, Any], dict[str, Any]], Any]:
    """The shape MCP gives the answer of an op whose tool answers through `mcp_op_result`."""
    output = OPERATIONS_BY_NAME[op].output_model

    def shape(answer: dict[str, Any], arguments: dict[str, Any]) -> Any:
        leaned = lean_results.mcp_op_result(op, answer, arguments, None, toolset="all")
        return lean_results.keep_coverage(output, answer, leaned)

    return shape


# The ops whose tool shapes the answer another way: `loom_search` reads the caller's home
# namespace, which for a token of one namespace is that one, and drops it from each hit.
_MCP_SHAPE: dict[str, Callable[[dict[str, Any], dict[str, Any]], Any]] = {
    "search.query": lambda answer, args: lean_results.lean_search_result(answer, args, NAMESPACE),
}


@dataclass(frozen=True)
class Parity:
    base: str
    org: str
    viewer: str = field(repr=False)
    # The tools an MCP connection of the viewer lists under the `all` toolset.
    tools: frozenset[str] = field(repr=False)


def _post(base: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return past_rate_limit_sync(
        lambda: httpx.post(
            f"{base}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=60
        )
    )


def _mcp(p: Parity, method: str, params: dict[str, Any], session: str = "") -> httpx.Response:
    headers = {
        "Authorization": f"Bearer {p.viewer}",
        "Accept": "application/json, text/event-stream",
        **({"Mcp-Session-Id": session} if session else {}),
    }
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    r = past_rate_limit_sync(
        lambda: httpx.post(f"{p.base}/mcp?toolset=all", json=body, headers=headers, timeout=60)
    )
    assert r.status_code == 200 and "error" not in r.json(), r.text[:400]
    return r


def _session(p: Parity) -> str:
    """A new MCP session whose client name is the requests' agent, so the connection
    calls as that agent."""
    hello = {"protocolVersion": _MCP_PROTOCOL, "capabilities": {}, "clientInfo": {"name": AGENT}}
    return _mcp(p, "initialize", hello).headers["Mcp-Session-Id"]


@pytest.fixture(scope="module")
def parity(control_plane_url: str) -> Parity:
    from server.auth.jwt import mint_token

    org = unique_org("read-parity")

    def token(role: str) -> str:
        return mint_token(
            subject=f"parity-{role}", org=org, namespaces=[NAMESPACE], roles=[role], ttl_seconds=900
        )

    writer = token("writer")
    scope = {"org": org, "namespace": NAMESPACE}
    seed: list[tuple[str, dict[str, Any]]] = [
        ("memory.set", {**scope, "agent": AGENT, "memory_key": "parity-note", "value": {"text": NOTE}}),
        ("knowledge.add", {**scope, "source_uri": "parity/runbook.md", "title": "Release runbook", "content": RUNBOOK, "tags": ["parity"]}),
        ("run.begin", {**scope, "agent": AGENT, "run_id": "run-parity", "goal": "Check the release runbook"}),
        ("run.complete", {**scope, "run_id": "run-parity", "status": "completed", "final_response": "The runbook is current."}),
    ]  # fmt: skip
    for op, body in seed:
        r = _post(control_plane_url, writer, op, body)
        assert r.status_code == 200, f"{op}: {r.text[:300]}"
    p = Parity(control_plane_url, org, token("viewer"), frozenset())
    listed = _mcp(p, "tools/list", {}, _session(p)).json()["result"]["tools"]
    return Parity(control_plane_url, org, p.viewer, frozenset(t["name"] for t in listed))


def _http(p: Parity, op: str, body: dict[str, Any]) -> tuple[int, Any]:
    r = _post(p.base, p.viewer, op, body)
    return r.status_code, r.json()


def _sdk(p: Parity, op: str, body: dict[str, Any]) -> Outcome:
    async def call() -> Outcome:
        async with Agent(
            org=p.org, namespace=NAMESPACE, agent=AGENT, api_key=p.viewer, base_url=p.base
        ) as agent:
            try:
                return "answer", await agent.call(op, body)
            except LoomError as e:
                return "refusal", e.code

    return asyncio.run(call())


def _cli(p: Parity, op: str, body: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> Outcome:
    capsys.readouterr()
    code = cli.main(["call", op, "--data", json.dumps(body), "--server", p.base])
    out, err = capsys.readouterr()
    if code == 0:
        return "answer", json.loads(out)
    assert code == 1, err
    named = _CLI_CODE.search(err)
    assert named is not None, err
    return "refusal", named.group(1)


def _mcp_call(p: Parity, op: str, body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The arguments MCP was sent and its `tools/call` result: through the op's own tool
    when the listing has it, else through `loom_op`. The body keeps its org: MCP fills a
    missing org from the connection, which for a code op is the code plane's."""
    tool = OPERATIONS_BY_NAME[op].mcp_tool_name
    args = dict(body)
    if tool == "loom_search":
        args.pop("namespace")
    params = (
        {"name": tool, "arguments": args}
        if tool in p.tools
        else {"name": "loom_op", "arguments": {"op": op, "arguments": args}}
    )
    result = _mcp(p, "tools/call", params, _session(p)).json()["result"]
    return args, result


@pytest.mark.parametrize("vector", VECTORS, ids=[v["op"] for v in VECTORS])
def test_every_leg_gives_the_same_answer(
    parity: Parity,
    vector: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    op, request = vector["op"], vector["request"]
    body = {**request, "org": parity.org} if "org" in request else dict(request)
    volatile = vector.get("volatile", [])
    monkeypatch.setenv("LOOM_API_KEY", parity.viewer)

    status, answered = _http(parity, op, body)
    http: Outcome
    if "refusal" in vector:
        refusal = vector["refusal"]
        http = ("refusal", answered["detail"]["code"])
        assert (status, http[1]) == (refusal["status"], refusal["code"]), answered
    else:
        assert status == 200, answered
        OPERATIONS_BY_NAME[op].output_model.model_validate(answered)
        http = ("answer", answered)
    legs = {"http": http, "sdk": _sdk(parity, op, body), "cli": _cli(parity, op, body, capsys)}
    seen = {name: (kind, normalized(value, volatile)) for name, (kind, value) in legs.items()}
    assert seen == dict.fromkeys(legs, seen["http"])

    args, result = _mcp_call(parity, op, body)
    shown = result["structuredContent"]
    if op in _MCP_HIDDEN_OPS:
        assert result["isError"] is True and shown["code"] == "OP_NOT_ON_MCP", result
    elif "refusal" in vector:
        assert result["isError"] is True and shown["code"] == http[1], result
    else:
        assert result["isError"] is False, result
        shaped = _MCP_SHAPE.get(op, _mcp_op_shape(op))(answered, args)
        assert normalized(shown, volatile) == normalized(shaped, volatile)
