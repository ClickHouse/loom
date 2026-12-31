"""`searched`: a `memory.search`, a `memory.get` and a `loom_search` that find nothing say
where they looked, and never that a row the caller may not read matched.

The real operations, gates and handlers, served in this process (`_in_process.served`). Runs
under both authorities (the `integration-postgres` job names the file). Skips without
LOOM_CH_HOST."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from server.core.read_envelope import ABSENCE_SENTENCE
from server.memory.app import private_notes
from server.memory.app.search import taken_up
from server.settings import settings
from tests.integration import _in_process
from tests.integration.test_private_notes import ANN, HOME, KEY, TEAM, TEXT, _Team
from tests.integration.test_private_notes import team as team  # the fixture
from tests.integration.test_private_reads import _events
from tests.integration.test_private_reads import unhurried as unhurried  # the fixture

pytestmark = pytest.mark.usefixtures("unhurried")

TEAM_ALONE = f"Nothing found. Searched: {TEAM}, nothing else."
WITH_NOTES = f"Nothing found. Searched: {TEAM} and your private notes, nothing else."
ASKS: dict[str, dict[str, Any]] = {
    "memory.search": {"query": TEXT},
    "memory.get": {"agent": "helper", "memory_key": KEY},
    "search.query": {"query": TEXT, "namespace_scope": "this"},
}


async def _said(team: _Team, who: str, **more: Any) -> dict[str, str | None]:
    """What each read of `who` says about where it looked, None for no such field."""
    return {op: (await team.ok(who, op, **ask, **more)).get("searched") for op, ask in ASKS.items()}


async def test_same_sentence_with_and_without_a_hidden_match(
    team: _Team, mint_test_token: Callable[..., str]
) -> None:
    """A match in another person's notes, in a namespace the token does not reach and in
    another user's memories."""
    team.tokens["cyd"] = mint_test_token(
        org=team.org, subject="cyd@loom.test", namespaces=[TEAM], is_service_account=False
    )
    before = await _said(team, "cyd", user_id="cyd")
    assert before == dict.fromkeys(ASKS, WITH_NOTES)
    row = {"agent": "helper", "memory_key": KEY, "value": TEXT, "memory_type": "semantic"}
    await team.note()
    await team.ok("ann", "memory.set", **row, namespace="payroll")
    await _in_process.drain()
    assert await _said(team, "cyd", user_id="cyd") == before
    await team.ok("ann", "memory.set", **row, user_id="ann")
    await _in_process.drain()
    # loom_search takes no user: it answers the row, and says nothing of where it looked.
    assert await _said(team, "cyd", user_id="cyd") == before | {"search.query": None}


async def test_private_part_follows_the_caller(team: _Team) -> None:
    """A person reads it before they have a home; a service account and a person's token
    that does not reach the home never do."""
    asked = {"ann": WITH_NOTES, "bot": TEAM_ALONE, "tool": TEAM_ALONE}
    await team.ok("bob", "grants.create", subject=ANN, role="writer")
    for who, sentence in asked.items():
        assert await _said(team, who) == dict.fromkeys(ASKS, sentence), who
    await team.note(memory_key="another", value="The staging database is rebuilt on Mondays")
    await _in_process.drain()
    for who, sentence in asked.items():
        assert await _said(team, who) == dict.fromkeys(ASKS, sentence), who
    then = {"as_of": "2026-01-01T00:00:00Z"}
    assert (await team.ok("ann", "memory.get", **ASKS["memory.get"], **then))["searched"] == (
        TEAM_ALONE
    )


@pytest.mark.parametrize("fails", ["home_of", "searched"])
async def test_only_the_caller_is_told_that_their_notes_were_not_read(
    team: _Team, monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    """The read of the notes failed, or only the question whether the caller has any did: a
    get, whose ledger row counts its whole answer, is filed in no team."""

    async def failing(*_: Any, **__: Any) -> None:
        raise TimeoutError

    monkeypatch.setattr(private_notes, fails, failing)
    assert await _said(team, "ann") == dict.fromkeys(
        ASKS, f"{TEAM_ALONE} Not searched in time: your private notes."
    )
    rows, _ = await _events(team, TEAM)
    assert [r["operation"] for r in rows] == ["memory.search", "search.query"]


async def test_a_named_set_is_what_it_names(team: _Team) -> None:
    """The notes are those about the namespace the memory section reads, whichever one the
    request is addressed to."""
    ask = {"query": TEXT, "sections": ["memory", "knowledge"]}
    to_team = await team.ok("ann", "search.query", **ask, namespace=HOME, namespaces=[TEAM])
    assert to_team["searched"] == WITH_NOTES
    to_home = await team.ok("ann", "search.query", **ask, namespaces=[HOME])
    assert to_home["searched"] == f"Nothing found. Searched: {HOME}, nothing else."


async def test_every_namespace_read_is_named_and_a_failed_one_apart(
    team: _Team, mint_test_token: Callable[..., str], monkeypatch: pytest.MonkeyPatch
) -> None:
    others = ["deploy", "ops"]
    team.tokens["bot"] = mint_test_token(
        org=team.org, subject="release-bot", roles=["admin"], namespaces=[TEAM, *others]
    )
    for namespace in others:
        await team.ok("bot", "namespace.register", namespace=namespace, owner_email="")
        await team.ok("bot", "namespace.mark_seen", namespace=namespace)
    every = f"Nothing found. Searched: {TEAM}, deploy, ops, nothing else."

    async def said(op: str, scope: str) -> Any:
        return (await team.ok("bot", op, query=TEXT, namespace_scope=scope))["searched"]

    assert await said("memory.search", "all_mine") == every
    assert await said("search.query", "all_mine") == every
    assert await said("memory.search", "taken_up") == every

    read = taken_up.namespace_hits

    async def failing(nested: Any, ns: str) -> taken_up.NamespaceHits:
        if ns == "ops":
            raise RuntimeError
        return await read(nested, ns)

    monkeypatch.setattr(taken_up, "namespace_hits", failing)
    assert await said("memory.search", "taken_up") == (
        f"Nothing found. Searched: {TEAM}, deploy, nothing else. Not searched in time: ops."
    )


async def _tool(team: _Team, name: str, toolset: str, **arguments: Any) -> tuple[str, Any]:
    """The text and the structured content of one tool call of Ann's."""
    r = await team.http.post(
        "/mcp",
        params={"toolset": toolset},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": {"org": team.org, **arguments}},
        },
        headers={
            "Authorization": f"Bearer {team.tokens['ann']}",
            "Accept": "application/json, text/event-stream",
        },
        timeout=60,
    )
    result = r.json()["result"]
    return result["content"][0]["text"], result["structuredContent"]


async def test_get_and_loom_search(
    team: _Team, mint_test_token: Callable[..., str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over MCP the text of each starts with the sentence, and a search that abstains says it
    beside its nearest memories, which over HTTP are the answer. An answer that found
    something has no word of it."""
    team.tokens["ann"] = mint_test_token(
        org=team.org, subject=ANN, namespaces=[TEAM, HOME], is_service_account=False
    )
    tools = {
        "loom_search": ("search.query", "context", ASKS["search.query"]),
        "loom_memory_search": ("memory.search", "assistant", ASKS["memory.search"]),
    }
    for tool, (_, toolset, ask) in tools.items():
        text, structured = await _tool(team, tool, toolset, **ask)
        assert text.startswith(WITH_NOTES + "\n"), tool
        assert structured["searched"] == WITH_NOTES, tool
    (reply,) = await team.mcp(("memory.get", {"namespace": TEAM, **ASKS["memory.get"]}))
    assert reply["result"]["structuredContent"]["searched"] == WITH_NOTES
    lead = f"{WITH_NOTES}\nSearched memory. {ABSENCE_SENTENCE}\n{{"
    assert reply["result"]["content"][0]["text"].startswith(lead)

    await team.ok("bob", "memory.set", agent="helper", memory_key=KEY, value=TEXT)
    await _in_process.drain()
    assert await _said(team, "ann") == dict.fromkeys(ASKS)
    for tool, (_, toolset, ask) in tools.items():
        text, structured = await _tool(team, tool, toolset, **ask)
        assert "searched" not in structured and "Nothing found" not in text, tool

    monkeypatch.setattr(settings, "memory_search_abstain_threshold", 0.95)
    for tool, (op, toolset, ask) in tools.items():
        out = await team.ok("ann", op, **ask)
        memory = out.get("memory", out)
        assert memory["abstain"] and memory["results"] and "searched" not in out, op
        text, structured = await _tool(team, tool, toolset, **ask)
        assert text.startswith(WITH_NOTES + "\n") and KEY in text, tool
