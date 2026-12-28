"""What a read of each census class serves per `include_per_item` value, transport and
client build, over HTTP and MCP. The readers are on the copy's list, so what an answer
leaves out is the scope's doing alone.

Against a server that requires sign-in, of a mirrored passage: a read serves it unless
asked not to, a recall serves it only when asked, and an earlier client's automatic read
over HTTP serves it with its own rows and is told so. In this process, on rows another
writer stored labelled with a copy's item and a row a reader wrote after reading that copy,
kept for the reader (`per_item_writes`): a bulk read serves the first only when asked and
the second to its writer unless asked not to. A rendered block serves neither, nor a
decision drawn from the copy, whatever it is sent: it takes no field and names a sent one
in `ignored_args` (`server.operations.per_item_census`)."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from tests.integration._per_item_entry import per_item_entry
from tests.integration.fixtures.access import (
    COPY_READER,
    OrgCaller,
    expected_per_item,
    release_build,
    signed_mirror,
)
from tests.integration.per_item_world import AGENT, ENG
from tests.integration.per_item_world import ROWS as STORED
from tests.integration.per_item_writes import (  # noqa: F401 — fixture reuse
    labelled_reads,
    per_item,
    served,
    writes,
)
from tests.integration.test_instructions_plan_per_item import STATED, TAG

if TYPE_CHECKING:
    from tests.integration.per_item_world import PerItemWorld
    from tests.integration.per_item_writes import Writes

# The row x writes after reading the copy `P`, which is kept for x.
KEPT, KEPT_TEXT = "kept-note", "The list price rises four percent next quarter."
# The decision bot w's run writes after reading `P`, stored labelled with it.
DECISION, DECISION_TEXT = "price-decision", "Ship the price list with the export screen."


def _sent_over_mcp(entry: dict[str, Any]) -> dict[str, Any]:
    """`entry` as an MCP answer carries it: without its null fields, which the transport
    leaves out of every answer (`server.transport.lean_results.lean`)."""
    return {k: v for k, v in entry.items() if v is not None}


def _below(version: str) -> str:
    """The highest version under `version` that differs in one number."""
    major, minor, patch = (int(n) for n in version.split("."))
    if patch:
        return f"{major}.{minor}.{patch - 1}"
    return f"{major}.{minor - 1}.999" if minor else f"{major - 1}.999.999"


def _found(answer: dict[str, Any]) -> list[str]:
    return [hit["content"] for hit in answer["results"]]


async def test_an_entry_build_is_this_release_and_one_below_it_an_earlier_one(
    mint_test_token: Callable[..., str],
) -> None:
    """Fails when a first-party client's build at its entry is served as an earlier one,
    or a build just below it, an unnamed client or no header as this release."""
    from server.core.client_build import PER_ITEM_RELEASE

    secret = f"the vault code {uuid4().hex} opens the east archive"
    earlier = expected_per_item(None, "admitted", "own", 0)
    async with signed_mirror("per-item-census", secret, mint_test_token) as world:
        reader = world.person(COPY_READER)

        async def search(build: str | None) -> dict[str, Any]:
            headers = {"X-Loom-SDK": build} if build else None
            found = await world.http(
                reader, "knowledge.search", headers, query=secret, namespace_scope="this"
            )
            assert secret in _found(found), build
            return found

        for client, entry in sorted(PER_ITEM_RELEASE.items()):
            assert per_item_entry(await search(release_build(client))) is None, client
            assert per_item_entry(await search(f"{client}/{_below(entry)}")) == earlier, client
        for build in (None, "loom-unnamed/9.0.0", "not a build"):
            assert per_item_entry(await search(build)) == earlier, build


async def test_a_read_and_a_recall_serve_what_include_per_item_asks(
    mint_test_token: Callable[..., str],
) -> None:
    """Fails when a read or a recall serves the passage other than its class and
    `include_per_item` say, counts it otherwise, or an MCP call is read as an earlier
    client's."""
    secret = f"the harbour key {uuid4().hex} opens the west gate"
    build = {"X-Loom-SDK": release_build("loom-py")}
    async with signed_mirror("per-item-census", secret, mint_test_token) as world:
        reader = world.person(COPY_READER)

        async def http(op: str, headers: dict[str, str], **fields: Any) -> dict[str, Any]:
            return await world.http(reader, op, headers, **fields)

        async def mcp(op: str, **fields: Any) -> dict[str, Any]:
            return await world.mcp(reader, op, **fields)

        # A read serves the passage unless asked not to; leaving it out counts it.
        for sent, served, entry in (
            ({}, True, None),
            ({"include_per_item": True}, True, None),
            ({"include_per_item": "own"}, False, expected_per_item("own", "none", "own", 1)),
            ({"include_per_item": False}, False, expected_per_item(False, "none", "none", 1)),
        ):
            found = await http(
                "knowledge.search", build, query=secret, namespace_scope="this", **sent
            )
            assert (secret in _found(found), per_item_entry(found)) == (served, entry), sent

        # A recall serves it only when asked, and counts in every case.
        for sent, served, entry in (
            ({}, False, expected_per_item(None, "none", "none", 1)),
            ({"include_per_item": False}, False, expected_per_item(False, "none", "none", 1)),
            ({"include_per_item": "own"}, False, expected_per_item("own", "none", "own", 1)),
            ({"include_per_item": True}, True, expected_per_item(True, "admitted", "admitted", 0)),
        ):
            packed = await http("context.pack", build, query=secret, include_knowledge=True, **sent)
            assert (secret in packed["rendered"], per_item_entry(packed)) == (served, entry), sent

        # An MCP call names no build and is never an earlier client's automatic read. Its
        # answer leaves out the entry's null fields.
        for sent, served, entry in (
            ({}, True, None),
            (
                {"include_per_item": False},
                False,
                _sent_over_mcp(expected_per_item(False, "none", "none", 1)),
            ),
        ):
            found = await mcp("knowledge.search", query=secret, namespace_scope="this", **sent)
            assert (secret in _found(found), per_item_entry(found)) == (served, entry), sent


async def _kept(made: Writes) -> None:
    """x reads the copy `P`, then writes `KEPT`, which is kept for x."""
    await made.read(made.w.item_p)
    wrote = await made.ok(KEPT, KEPT_TEXT)
    assert wrote["withheld"]["kept_in"] == {"namespace": ENG, "user_id": "x"}, wrote


async def _answers(w: PerItemWorld, who: str, op: str, **fields: Any) -> list[dict[str, Any]]:
    """`who`'s answers to `op`: over HTTP from this release's Python SDK, and as an MCP
    `loom_op` call."""
    caller, token = OrgCaller(w.org, w.http), w.tokens[who]
    build = {"X-Loom-SDK": release_build("loom-py")}
    return [await caller.http(token, op, build, **fields), await caller.mcp(token, op, **fields)]


async def test_a_bulk_read_serves_labelled_rows_only_when_asked(
    writes: Writes,  # noqa: F811
) -> None:
    """Bot w stored its rows in `eng` labelled with the copy `P`, whose list names x and l,
    and x's row written after reading `P` is kept for x. Fails when a `memory.list` over
    HTTP or MCP serves l another writer's labelled rows other than `include_per_item` says,
    withholds x's kept row from x unless sent `false`, or does not count what it leaves
    out."""
    w = writes.w
    await _kept(writes)

    async def listed(who: str, sent: object, **body: Any) -> list[tuple[set[str], Any]]:
        """`who`'s `memory.list` of `eng` over each transport, sent `sent` (None: no
        field): the keys it served of bot w's rows and x's kept one, and its entry."""
        asked = {} if sent is None else {"include_per_item": sent}
        found = await _answers(w, who, "memory.list", namespace=ENG, agent=AGENT, **body, **asked)
        keys = {*STORED, KEPT}
        return [({e["memory_key"] for e in a["entries"]} & keys, per_item_entry(a)) for a in found]

    def counted(entry: Any, sent: object, rows: str) -> bool:
        """Whether `entry` names `sent`, no item and `rows` served, and a count of what the
        list left out."""
        if entry is None or entry.get("left_out") is None:
            return False
        said = (entry.get("requested"), entry["served"], entry["reason"])
        return said == (sent, {"items": "none", "rows": rows}, "left_out")

    # Unasked, a bulk read serves none of another writer's labelled rows, and counts at
    # least those rows among what it left out.
    for sent, rows in ((None, "own"), ("own", "own"), (False, "none")):
        for keys, entry in await listed("l", sent):
            assert not keys and counted(entry, sent, rows), (sent, entry)
            assert entry["left_out"] >= len(STORED), entry
    # Asked, it serves them, and counts none left out.
    for keys, entry in await listed("l", True):
        assert keys == set(STORED) and not (entry and entry["left_out"]), (keys, entry)

    # x's own kept row is served to x unasked and under `own`, and left out and counted
    # under `false`.
    for sent, rows, kept in ((None, "own", True), ("own", "own", True), (False, "none", False)):
        for keys, entry in await listed("xw", sent, user_id="x"):
            assert (KEPT in keys) is kept and counted(entry, sent, rows), (sent, keys, entry)
            assert kept or entry["left_out"] >= 1, entry


async def _tag(w: PerItemWorld, keys: Sequence[str]) -> None:
    """Store the live rows of `keys` again, a version up, tagged for one repository as
    rules a person stated, which the instructions plan reads."""
    await w.store.execute(
        "INSERT INTO loom.memory SELECT * REPLACE (version + 1 AS version,"
        " arrayConcat(tags, {tags:Array(String)}) AS tags) FROM (SELECT * FROM loom.memory"
        " FINAL WHERE org = {org:String} AND has({keys:Array(String)}, memory_key)"
        " AND tombstoned_at IS NULL)",
        {"org": w.org, "tags": [TAG, *STATED], "keys": list(keys)},
    )


async def test_a_rendered_block_serves_no_per_item_row_whatever_it_is_sent(
    writes: Writes,  # noqa: F811
) -> None:
    """Beside bot w's labelled rows and x's kept row, w's run that read `P` writes a
    decision, stored labelled with `P`; all of them are tagged for one repository as rules
    a person stated. Fails when `decision.pr_block` or `memory.instructions_plan`, sent each
    `include_per_item` value or none, answers l or x over HTTP or MCP with the text of any
    of those rows, reads the field rather than naming it in `ignored_args`, or counts what
    it leaves out; or when x's plan no longer names bot w's rows as restricted, which shows
    it read them."""
    w = writes.w
    await _kept(writes)
    run = await writes.bot_run("decision-run", w.item_p)
    decision = {"namespace": ENG, "agent": AGENT, "memory_key": DECISION}
    decision |= {"value": DECISION_TEXT, "memory_type": "decision"}
    decided = await w.ok("wr", "memory.set", decision, **run)
    assert decided["withheld"]["kept_in"] is None, decided
    await _tag(w, [*STORED, KEPT, DECISION])

    texts = (*STORED.values(), KEPT_TEXT, DECISION_TEXT)
    blocks = {
        "decision.pr_block": {"repo": "github.com/acme/widgets", "pr_number": 1},
        "memory.instructions_plan": {
            "repo": TAG,
            "namespaces": [ENG],
            "client": "claude-code",
            "files": [],
            "user_id": "x",
        },
    }
    for who in ("l", "x"):
        for op, fields in blocks.items():
            for sent in (None, True, "own", False):
                asked = {} if sent is None else {"include_per_item": sent}
                for answer in await _answers(w, who, op, namespace=ENG, **fields, **asked):
                    said = json.dumps(answer)
                    assert not [t for t in texts if t in said], (who, op, sent, said[:600])
                    ignored = "include_per_item" in (answer.get("ignored_args") or ())
                    assert ignored is bool(asked), (who, op, sent, answer.get("ignored_args"))
                    assert per_item_entry(answer) is None, (who, op, sent, answer)
                    if op == "memory.instructions_plan" and who == "x":
                        named = {r["key"] for r in answer.get("restricted") or ()}
                        assert set(STORED) <= named, (sent, named)
