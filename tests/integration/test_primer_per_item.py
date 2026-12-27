"""The MCP primer's profile over sections that carry per-item entries, in this process over
HTTP and MCP (`per_item_writes`): x read the copy `P`, whose list names x and l; r reads
`eng` and `P`'s list leaves r out.

`eng` holds three profile sections, each a `profile` row written with `memory.set`. x
wrote `style` before reading anything, so it carries no item. x wrote `persona` after
reading `P`, so it is kept for x and carries `P`'s item set. Bot w wrote `glossary` in a
run that read `P`, so it is stored for the readers `P`'s list admits.

Each surface that inlines the profile renders it as the connection's `include_per_item`
asks, and none is marked `mirrored`: with none named, or `own`, x's primer inlines
`style` and `persona`, counts `glossary`'s document in the left-out line and names
`persona` in the line after it, whatever `recall_per_item` says; `false` inlines `style`
alone and counts `P` once, which both sections it leaves out carry; `true` inlines all
three and names `persona`, and with `recall_per_item` at `off` inlines `persona` but not
`glossary`, which the limit lets x read on x's own rows alone, so its line says sections
may have been left out. l, whom `P`'s list names too, gets no line that names a section,
and r gets neither section and no count.

`xp` is a token of another sign-in session of x that read nothing, so what its writes
carry comes from its own reads. A primer that inlined `persona` records an item read of
`P`, and `xp`'s `memory.set` into `eng` is then kept for x; a primer at `false` records
none, and the write is stored in `eng`. `profile.render` serves all three and records the
read the same way. `context.pack` without the field serves neither section that carries
items and counts their one document; at `own` it serves `persona` and names it in its
`applied`. Once x deletes `persona` no primer names it, and a session that never inlined
it writes into `eng`; shared as labelled, it is still inlined and named. The Claude Code plugin's
connection and its start pack serve and name `persona`, and the pack is not marked
`mirrored`, so the plugin does not flag the session, whose write is kept for x.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
import pytest_asyncio

from server.core import instances
from server.settings import settings
from tests.integration.per_item_writes import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    SHADOW,
    Writes,
    labelled_reads,
    per_item,
    served,
    writes,
)

pytestmark = pytest.mark.asyncio

# Each section's text, by label.
SECTIONS = {
    "style": "Answer in short paragraphs.",
    "persona": "The pricing lead for the spring launch.",
    "glossary": "List price means the price before any discount.",
}
# What `xp` writes into `eng` after its reads.
NOTE = "The spring price list goes out on Monday."
# The sign-in session of `xp`, and the writer identity key its item reads go under.
PRIMER_SESSION = "s-primer"
PRIMER_KEY = f"wid:ses:{PRIMER_SESSION}"
HELLO = {"protocolVersion": "2025-11-25", "capabilities": {}}
# Each surface that inlines the profile: its request, and where its answer holds the text.
SURFACES: dict[str, tuple[str, dict[str, Any], tuple[Any, ...]]] = {
    "initialize": (
        "initialize",
        {**HELLO, "clientInfo": {"name": "acme-client", "version": "1"}},
        ("instructions",),
    ),
    "server/discover": ("server/discover", {}, ("instructions",)),
    "the loom prompt": ("prompts/get", {"name": "loom"}, ("messages", 0, "content", "text")),
    "loom://primer": ("resources/read", {"uri": "loom://primer"}, ("contents", 0, "text")),
    "loom_activate": (
        "tools/call",
        {"name": "loom_activate", "arguments": {}},
        ("structuredContent", "primer"),
    ),
}
# The connection the Claude Code plugin's MCP entry opens, outside code mode.
PLUGIN_PATH = "/mcp?toolset=coding&schema_profile=plugin"
# The left-out line by its count of documents; None when the render could not count what
# it left out.
LEFT_OUT: dict[int | None, str] = {
    1: "Profile sections that carry 1 per-item document were left out",
    2: "Profile sections that carry 2 per-item documents were left out",
    None: "Profile sections that carry per-item content may have been left out",
}
OWN_LINE = (
    "Your profile section 'persona' carries restricted items: inlining it is a per-item read, "
    "so this session's writes carry those items too, and readers the items' access lists "
    "leave out cannot read those writes. To end that, reconnect with `include_per_item=false` "
    "in the connection URL, or delete the section and reconnect; the writes of a session that "
    "does not inline it stop carrying those items once 8h have passed since it was last "
    "inlined."
)
# The same line on the plugin's connection, whose user sets the plugin's options instead.
PLUGIN_OWN_LINE = OWN_LINE.replace(
    "reconnect with `include_per_item=false` in the connection URL, or delete the section and "
    "reconnect;",
    "set the plugin's `automatic_per_item` option to false and `include_per_item=false` in "
    "its `server_url`, or delete the section, and start a new session;",
)
# What the connection URL names and the deployment's `recall_per_item`, and what x's
# primer shows: the sections it inlines, how many documents it counts as left out (0 for
# no line), and whether it names `persona`. At `off` the limit lets x read the sets that
# carry `P`'s items on x's own rows alone, so `glossary` is never read, and its line counts
# nothing.
ASKED: dict[str, tuple[str, str, set[str], int | None, bool]] = {
    "none": ("", "any", {"style", "persona"}, 1, True),
    "none at off": ("", "off", {"style", "persona"}, 1, True),
    "own": ("&include_per_item=own", "any", {"style", "persona"}, 1, True),
    "false": ("&include_per_item=false", "any", {"style"}, 1, False),
    "true": ("&include_per_item=true", "any", {"style", "persona", "glossary"}, 0, True),
    "true at off": ("&include_per_item=true", "off", {"style", "persona"}, None, True),
}


def _section(label: str, **more: Any) -> dict[str, Any]:
    """The `memory.set` body of the profile section `label` in `eng`."""
    body = {"namespace": ENG, "agent": AGENT, "memory_key": label, "memory_type": "profile"}
    return {**body, "value": SECTIONS[label], **more}


async def _sections(world: Writes) -> None:
    """The three sections in `eng`, each checked stored as the docstring says."""
    w = world.w
    await world.ok("style", SECTIONS["style"], memory_type="profile")
    await world.read(w.item_p)
    await world.ok("persona", SECTIONS["persona"], memory_type="profile")
    sent = await world.bot_run("bot-glossary", w.item_p)
    await w.ok("wr", "memory.set", _section("glossary"), **sent)
    stored = {label: await world.heads(label) for label in SECTIONS}
    (style,) = stored["style"]
    assert (style["namespace"], style["user_id"]) == (ENG, "-") and not style["item_set_id"]
    (persona,) = stored["persona"]
    assert (persona["namespace"], persona["user_id"]) == (SHADOW, "x"), stored
    assert persona["item_set_id"], stored
    (glossary,) = stored["glossary"]
    assert (glossary["namespace"], glossary["user_id"]) == (SHADOW, "-"), stored
    assert glossary["item_set_id"], stored


@pytest_asyncio.fixture
async def primed(
    writes: Writes,  # noqa: F811
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> Writes:
    """The three sections, and `xp`: a writer token of another sign-in session of x. Every
    live replica runs this build, so a person's reads record their items."""
    monkeypatch.setattr(instances, "every_live_replica_at", lambda *_a, **_k: True)
    await _sections(writes)
    w = writes.w
    w.tokens["xp"] = mint_test_token(
        org=w.org,
        namespaces=[ENG],
        roles=["writer"],
        subject="x",
        is_service_account=False,
        session_id=PRIMER_SESSION,
        first_party=True,
    )
    return writes


async def _primer(
    world: Writes, who: str, surface: str, query: str = "", *, path: str = "/mcp?toolset=core"
) -> str:
    """The primer text `who`'s connection, whose URL is `path` and ends with `query`, reads
    on `surface`; checked marked no `mirrored`."""
    method, params, at = SURFACES[surface]
    headers = {
        "Authorization": f"Bearer {world.w.tokens[who]}",
        "Accept": "application/json, text/event-stream",
    }
    if method not in ("initialize", "server/discover"):  # the two a session opens with
        headers["Mcp-Session-Id"] = uuid.uuid4().hex
    rpc = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    r = await world.w.http.post(f"{path}{query}", json=rpc, headers=headers)
    assert r.status_code == 200, f"{surface}: {r.status_code} {r.text[:400]}"
    found: Any = r.json()["result"]
    assert found.get("isError") is not True, found
    marked = {"type": "text", "text": json.dumps({"mirrored": True})}
    assert marked not in (found.get("content") or []), surface
    for step in at:
        found = found[step]
    return str(found)


async def _write(world: Writes, key: str) -> dict[str, Any]:
    """`xp`'s `memory.set` of `key` into `eng`, and the one row it stored."""
    body = {"namespace": ENG, "agent": AGENT, "memory_key": key, "value": NOTE}
    out = dict(await world.w.ok("xp", "memory.set", body))
    (head,) = await world.heads(key)
    return {**out, "stored": (head["namespace"], head["user_id"])}


async def _kept_for_x(world: Writes, key: str) -> None:
    out = await _write(world, key)
    assert out["withheld"]["kept_in"] == {"namespace": ENG, "user_id": "x"}, out
    assert out["stored"] == (SHADOW, "x"), out


async def _stored_in_eng(world: Writes, key: str) -> None:
    out = await _write(world, key)
    assert out.get("withheld") is None and out["stored"] == (ENG, "-"), out


async def _items_read(world: Writes) -> set[str]:
    """The items `xp`'s reads recorded under its writer identity key."""
    rows = await world.w.store.query_all(
        "SELECT item FROM loom.run_reads WHERE org = {org:String} AND run_key = {key:String}"
        " AND kind = 'item' SETTINGS select_sequential_consistency = 1",
        {"org": world.w.org, "key": PRIMER_KEY},
    )
    return {str(r["item"]) for r in rows}


def _entry(answer: dict[str, Any]) -> dict[str, Any]:
    """The answer's `include_per_item` entry."""
    (entry,) = (e for e in answer["applied"] if e["field"] == "include_per_item")
    return dict(entry)


@pytest.mark.parametrize("asked", ASKED)
async def test_each_surface_inlines_counts_and_names_as_the_connection_asks(
    primed: Writes, asked: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a surface inlines a section the connection's value leaves out, or leaves
    out one it serves, when the left-out line is missing or counts another number, or when
    the line naming the caller's own sections with per-item entries is missing, names
    another section or follows no left-out line it should follow."""
    query, limit, inlined, left_out, named = ASKED[asked]
    monkeypatch.setattr(settings, "knowledge_recall_per_item_default", limit)
    for surface in SURFACES:
        text = await _primer(primed, "xw", surface, query)
        for label, value in SECTIONS.items():
            assert (value in text) == (label in inlined), (surface, label)
        for count, line in LEFT_OUT.items():
            assert (line in text) == (count == left_out), (surface, count)
        assert (OWN_LINE in text) == named, surface
        if named and left_out != 0:
            assert text.index(LEFT_OUT[left_out]) < text.index(OWN_LINE), surface
        assert "'glossary'" not in text and "'style'" not in text, surface


async def test_another_reader_of_the_items_gets_no_line_that_names_a_section(
    primed: Writes,
) -> None:
    """Fails when l's primer inlines x's kept section, names a section, or counts one that
    l's per-item check does not admit."""
    for surface in SURFACES:
        text = await _primer(primed, "l", surface, "&include_per_item=own")
        assert SECTIONS["style"] in text, surface
        assert SECTIONS["persona"] not in text and SECTIONS["glossary"] not in text, surface
        assert LEFT_OUT[1] in text, surface
        assert "restricted items" not in text, surface


async def test_a_reader_the_items_leave_out_gets_neither_section_and_no_count(
    primed: Writes,
) -> None:
    """Fails when r's primer inlines or counts a section that carries `P`'s items."""
    for surface in SURFACES:
        text = await _primer(primed, "r", surface)
        assert SECTIONS["style"] in text, surface
        assert SECTIONS["persona"] not in text and SECTIONS["glossary"] not in text, surface
        assert "left out" not in text and "restricted items" not in text, surface


async def test_a_primer_that_inlined_the_kept_section_keeps_the_sessions_next_write(
    primed: Writes,
) -> None:
    """Fails when the primer that inlined `persona` records no item read of `P` for its
    token, or when that token's next write into `eng` is not kept for x."""
    assert await _items_read(primed) == set()
    assert OWN_LINE in await _primer(primed, "xp", "initialize")
    assert await _items_read(primed) == {primed.w.item_p.source_uri}
    await _kept_for_x(primed, "after-primer")


async def test_a_primer_at_false_records_no_item_read_and_the_write_is_stored_in_eng(
    primed: Writes,
) -> None:
    """Fails when a primer that inlined no section with items records an item read, or
    when the token's next write is kept."""
    text = await _primer(primed, "xp", "initialize", "&include_per_item=false")
    assert SECTIONS["persona"] not in text and LEFT_OUT[1] in text
    assert await _items_read(primed) == set()
    await _stored_in_eng(primed, "after-false")


async def test_profile_render_serves_every_section_and_records_the_read(
    primed: Writes,
) -> None:
    """Fails when x's agent's `profile.render` leaves out a section x's check admits, or
    records no item read of what it served."""
    body = {"namespace": ENG, "agent": AGENT}
    out = await primed.w.ok("xp", "profile.render", body)
    assert out["labels"] == ["glossary", "persona", "style"], out
    assert await _items_read(primed) == {primed.w.item_p.source_uri}
    await _kept_for_x(primed, "after-render")


async def test_context_pack_counts_the_sections_document_and_at_own_serves_the_kept_one(
    primed: Writes,
) -> None:
    """Fails when the pack without the field serves a section that carries items or counts
    another number than the one document both carry, or when at `own` it serves another
    section than `persona` or names another."""
    body = {"namespace": ENG, "agent": AGENT, "only_sections": ["profile"]}
    pack = await primed.w.ok("xp", "context.pack", body)
    text = json.dumps(pack)
    assert SECTIONS["style"] in text
    assert SECTIONS["persona"] not in text and SECTIONS["glossary"] not in text
    entry = _entry(pack)
    assert entry["left_out"] == 1 and "own_sections" not in entry["served"], entry
    own = await primed.w.ok("xp", "context.pack", {**body, "include_per_item": "own"})
    text = json.dumps(own)
    assert SECTIONS["persona"] in text and SECTIONS["glossary"] not in text
    entry = _entry(own)
    assert entry["left_out"] == 1 and entry["served"]["own_sections"] == ["persona"], entry


async def test_a_deleted_section_is_named_no_more(primed: Writes) -> None:
    """Fails when a primer after x deleted `persona` still names it, or when a session
    that never inlined it has its write kept."""
    w = primed.w
    body = {"namespace": ENG, "agent": AGENT, "user_id": "x", "memory_key": "persona"}
    await w.ok("xw", "memory.delete", body)
    for surface in SURFACES:
        text = await _primer(primed, "xp", surface)
        assert SECTIONS["persona"] not in text and "restricted items" not in text, surface
    assert await _items_read(primed) == set()
    await _stored_in_eng(primed, "after-delete")


async def test_a_section_shared_as_labelled_is_still_inlined_and_named(primed: Writes) -> None:
    """Fails when x's section, revised to be stored for the readers its items admit,
    drops out of x's primer or its line."""
    w = primed.w
    revised = _section("persona", user_id="x", per_item_outcome="labelled")
    out = await w.ok("xw", "memory.set", revised)
    assert out["withheld"] is None, out
    for surface in SURFACES:
        text = await _primer(primed, "xp", surface)
        assert SECTIONS["persona"] in text and OWN_LINE in text, surface


async def test_the_plugins_connection_and_start_pack_name_the_kept_section_unflagged(
    primed: Writes,
) -> None:
    """Fails when the plugin's connection does not inline and name `persona`, when its
    start pack does not serve and name it or is marked `mirrored`, which flags the
    session, or when the session's next write is not kept for x."""
    text = await _primer(primed, "xp", "initialize", path=PLUGIN_PATH)
    assert SECTIONS["persona"] in text and PLUGIN_OWN_LINE in text
    body = {
        "namespace": ENG,
        "agent": AGENT,
        "mode": "startup",
        "only_sections": ["profile"],
        "include_per_item": "own",
    }
    pack = await primed.w.ok("xp", "context.pack", body, **{"X-Loom-Read": "automatic"})
    assert pack.get("mirrored") is not True, pack
    assert SECTIONS["persona"] in json.dumps(pack)
    assert _entry(pack)["served"]["own_sections"] == ["persona"], pack
    await _kept_for_x(primed, "session-write")
