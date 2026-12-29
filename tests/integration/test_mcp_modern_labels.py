# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""A 2026-07-28 MCP request's declared run labels its reads and writes as the run header
does, through the real operations over MCP and HTTP in this process, on a server that
requires a token (the world of `test_write_label_rules`).

A bot's stateless write that names, in `_meta.loom.run_id`, a run that read `notes` for
p1 is stored in the derived shadow as p1's row, as the same write under the header is. A
stateless read under a declared run is recorded under it, and a write that cites the run
(`derived_from_run`, as a plugin hook sends it) takes the restricted namespace it read. A
personal agent's stateless write that names no run and declares nothing, where people's
writes are labelled, is refused `derivation_required` and stores nothing.
"""

from __future__ import annotations

import json
from typing import Any

from server.memory.app import run_reads
from tests.integration._mcp_revisions import stateless
from tests.integration.test_write_label_rules import (  # noqa: F401 — fixture reuse
    NS,
    REGISTER,
    World,
    X,
    _run_for_p1,
    served,
    world,
)

RESTRICTED = "r1"  # read by p1 and by bot x, never by y


async def _call(w: World, token: str, tool: str, arguments: dict[str, Any], run: str = "") -> Any:
    """The result of one stateless `tools/call` as `token`, under `run` when named."""
    params = {"name": tool, "arguments": arguments}
    r = await stateless(w.http, token, "tools/call", params, run=run)
    assert r.status_code == 200, r.text[:400]
    return r.json()["result"]


async def test_a_stateless_write_under_its_declared_run_is_labelled_by_it(world: World) -> None:
    w = world
    await _run_for_p1(w, "m0")
    note = {"namespace": NS, "agent": "a", "memory_key": "hours", "value": "P1 meets at ten."}
    wrote = await _call(w, w.x, "loom_memory_set", note, run="m0")
    assert wrote["isError"] is False, wrote
    assert await w.rows("loom.memory", "memory_key", "hours") == [
        {"namespace": f"{NS}~derived", "user_id": "p1", "input_namespaces": ["user:p1/sa:x"]}
    ]


async def test_a_stateless_read_under_a_declared_run_labels_a_write_that_cites_it(
    world: World, mint_test_token: Any
) -> None:
    w = world
    bot = mint_test_token(org=w.org, namespaces=[NS, RESTRICTED], roles=["writer"], subject="sa:x")
    secret = {"namespace": RESTRICTED, "agent": "a", "memory_key": "audit"}
    # Content from outside Loom: a bot's write that declares nothing after reading nothing
    # is refused.
    stated = {**secret, "value": "The audit closes on the ninth.", "labels": []}
    await w.ok(bot, "memory.set", stated)
    await run_reads.begin(w.org, "m1", X)
    read = await _call(w, bot, "loom_memory_get", secret, run="m1")
    assert read["isError"] is False and read["structuredContent"]["found"], read
    recorded = await run_reads.reads_of(w.org, "run:m1")
    assert {entry.split("#")[0] for entry in recorded.entries} == {RESTRICTED}

    cited = {"namespace": NS, "agent": "a", "memory_key": "ship", "value": "Ship after it."}
    wrote = await w.ok(bot, "memory.set", {**cited, "derived_from_run": "m1"})
    assert (wrote["label_checked"], wrote["input_namespaces"]) == (True, [RESTRICTED])


async def test_a_personal_agents_stateless_write_that_declares_nothing_is_refused(
    world: World,
) -> None:
    from server.auth.jwt import mint_token

    w = world
    agent = mint_token(
        "sa:p1-helper", w.org, [NS], ["writer"], ttl_seconds=600, credential_kind="personal_agent"
    )
    await w.ok(w.admin, "namespace.register", {**REGISTER, "label_person_writes": True})
    note = {"namespace": NS, "agent": "a", "memory_key": "standup", "value": "Standup at ten."}
    refused = await _call(w, agent, "loom_memory_set", note)
    assert refused["isError"] is True, refused
    assert "derivation_required" in json.dumps(refused["structuredContent"]), refused
    assert await w.rows("loom.memory", "memory_key", "standup") == []


async def test_the_declared_run_wins_over_the_header(world: World) -> None:
    """A client that sends both is labelled by the run field: here the header names a run
    of no reads."""
    w = world
    await _run_for_p1(w, "m2")
    await run_reads.begin(w.org, "m3", X)
    note = {"namespace": NS, "agent": "a", "memory_key": "both", "value": "P1 is out Friday."}
    params = {"name": "loom_memory_set", "arguments": note}
    r = await stateless(w.http, w.x, "tools/call", params, run="m2", **{"X-Loom-Run-Id": "m3"})
    assert r.status_code == 200 and r.json()["result"]["isError"] is False, r.text[:400]
    assert await w.rows("loom.memory", "memory_key", "both") == [
        {"namespace": f"{NS}~derived", "user_id": "p1", "input_namespaces": ["user:p1/sa:x"]}
    ]
