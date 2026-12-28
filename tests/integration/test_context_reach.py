"""What a bot's search reads, on the stores a server uses, through the real HTTP routes and
the MCP endpoint in this process: the bot's roles name the world's ordinary and restricted
namespaces and a second one, the ordinary one and the second each holding one document the
search finds, and ada holds a grant on the ordinary one alone. The bot's default search,
as `search.query` and as `loom_search` on `?toolset=context`, reads both documents. With
ada's delegation it reads the first alone, and names and counts nothing of the second.
With `namespaces` it reads only those, and counts a name it cannot read as it counts one
that does not exist, on both paths."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from tests.integration._delegation import World, add_namespace, call_op
from tests.integration._delegation import world as world  # the fixture
from tests.integration.test_delegation_tokens import _grant_ada, _keyed_bot, _tokens
from tests.integration.test_delegation_tokens import served as served  # the fixture
from tests.unit._fleet import fleet_schema

pytestmark = pytest.mark.asyncio

# What both documents are embedded as, and what every search here asks.
TEXT = "the on-call rota for the acme storefront"


@pytest.fixture(autouse=True)
def _fleet_current(monkeypatch: pytest.MonkeyPatch) -> None:
    """This process sends no heartbeat, so every fleet gate reads the fleet as current."""
    from server.auth import machines
    from server.core import instances

    async def current(*_: Any) -> bool:
        return True

    monkeypatch.setattr(machines, "fleet_at", current)
    monkeypatch.setattr(instances, "fleet_at_cached", current)
    fleet_schema(monkeypatch, instances.schema_version())


@dataclass(frozen=True)
class BotSetup:
    """A bot whose roles name the world's ordinary and restricted namespaces and `second`,
    with its two tokens and the document the ordinary namespace and `second` each hold."""

    second: str  # the namespace ada holds no grant on
    own: str  # the bot's own token, on the ordinary namespace and `second`
    delegated: str  # the bot's token for ada
    uris: dict[str, str]  # the document of each namespace


async def _bot_setup(w: World) -> BotSetup:
    from tests.integration._mirrored_copy import document

    second = f"desk-{uuid.uuid4().hex[:6]}"
    await add_namespace(w.ch, w.org, second, classification="standard")
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    key = await _keyed_bot(w, bot, second)
    await _grant_ada(w, w.ordinary)
    delegated, _ = await _tokens(w, bot, key)
    own = w.mint(org=w.org, namespaces=[w.ordinary, second], roles=["viewer"], subject=f"sa:{bot}")
    uris = {w.ordinary: "kb://rota-first.md", second: "kb://rota-second.md"}
    for i, (ns, uri) in enumerate(uris.items()):
        await document(w.org, ns, uri, f"{TEXT}, desk {i}", title="Rota", embed=TEXT)
    return BotSetup(second=second, own=str(own), delegated=delegated, uris=uris)


async def _search(w: World, token: str, **extra: Any) -> httpx.Response:
    body = {
        "org": w.org,
        "namespace": w.ordinary,
        "query": TEXT,
        "sections": ["knowledge"],
        "search_mode": "semantic",
        "min_similarity": 0,
        "coverage": "full",
        **extra,
    }
    r = await call_op(w, token, "search.query", body)
    assert r.status_code == 200, r.text[:400]
    return r


def _served(r: httpx.Response) -> set[str]:
    return {h["source_uri"] for h in (r.json().get("knowledge") or {}).get("results") or []}


async def _loom_search(w: World, token: str, **extra: Any) -> str:
    """The `loom_search` answer on `?toolset=context`, as its JSON text."""
    arguments = {"namespace": w.ordinary, "query": TEXT, **extra}
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "loom_search", "arguments": arguments},
    }
    headers = {
        "Authorization": f"Bearer {token}",
        "Mcp-Session-Id": uuid.uuid4().hex,
        "Accept": "application/json, text/event-stream",
    }
    r = await w.client.post("/mcp?toolset=context", json=body, headers=headers)
    assert r.status_code == 200 and r.json()["result"]["isError"] is False, r.text[:400]
    return json.dumps(r.json()["result"])


async def test_a_bots_default_search_reads_every_namespace_its_roles_name(
    world: World,
) -> None:
    w = world
    setup = await _bot_setup(w)
    assert _served(await _search(w, setup.own)) == set(setup.uris.values())
    answer = await _loom_search(w, setup.own)
    assert all(uri in answer for uri in setup.uris.values()), answer[:600]


async def test_a_delegated_search_reads_only_what_the_person_also_reads(world: World) -> None:
    w = world
    setup = await _bot_setup(w)
    r = await _search(w, setup.delegated)
    assert _served(r) == {setup.uris[w.ordinary]}
    assert setup.second not in r.text and setup.uris[setup.second] not in r.text
    # A default search names no namespaces, so it counts none unread.
    assert "namespaces_unread_count" not in r.json()
    answer = await _loom_search(w, setup.delegated)
    assert setup.uris[w.ordinary] in answer, answer[:600]
    assert setup.second not in answer and setup.uris[setup.second] not in answer


async def test_a_named_set_reads_only_its_names_and_counts_an_unreadable_one_as_missing(
    world: World,
) -> None:
    w = world
    setup = await _bot_setup(w)
    first = await _search(w, setup.own, namespaces=[w.ordinary])
    assert _served(first) == {setup.uris[w.ordinary]}
    assert first.json()["namespaces_unread_count"] == 0

    def answer(text: str, out: dict[str, Any]) -> dict[str, Any]:
        """`out`, the answer whose text is `text`, without its timings, once neither names
        the second namespace and one name is counted unread."""
        assert setup.second not in text and setup.uris[setup.second] not in text
        assert out["namespaces_unread_count"] == 1
        for leg in (out.get("coverage") or {}).get("legs") or []:
            leg.pop("ms", None)
            leg.pop("tier", None)  # a time too: `cold` once a statement took long enough
        return out

    def over_mcp(text: str) -> dict[str, Any]:
        return answer(text, dict(json.loads(text)["structuredContent"]))

    unreadable, missing = [w.ordinary, setup.second], [w.ordinary, f"nope-{uuid.uuid4().hex[:6]}"]
    named = await _search(w, setup.delegated, namespaces=unreadable)
    assert _served(named) == {setup.uris[w.ordinary]}
    gone = await _search(w, setup.delegated, namespaces=missing)
    assert answer(named.text, named.json()) == answer(gone.text, gone.json())
    named_mcp = await _loom_search(w, setup.delegated, namespaces=unreadable)
    assert setup.uris[w.ordinary] in named_mcp, named_mcp[:600]
    gone_mcp = await _loom_search(w, setup.delegated, namespaces=missing)
    assert over_mcp(named_mcp) == over_mcp(gone_mcp)
