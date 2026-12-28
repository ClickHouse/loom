"""What a read of each census class serves per `include_per_item` value, transport and
client build, over HTTP and MCP. The readers are on the copy's list, so what an answer
leaves out is the scope's doing alone.

Against a server that requires sign-in, of a mirrored passage: a read serves it unless
asked not to, a recall serves it only when asked, and an earlier client's automatic read
over HTTP serves it with its own rows and is told so. In this process, on rows another
writer stored labelled with a copy's item and a row a reader wrote after reading that copy,
kept for the reader (`per_item_writes`): each bulk read (`memory.list`, `memory.keys`,
`memory.bulk_get`, the links `memory.export_evidence` exports, `namespace.snapshot`) serves
the first only when asked and the second to its writer unless asked not to, and counts
what it leaves out; a file's read serves either only when asked, and `own` the caller's
own. A rendered block serves neither, nor a decision drawn from the copy, whatever it is
sent: it takes no field and names a sent one in `ignored_args`
(`server.operations.per_item_census`). A pull request's block lists the decision a linked
run recorded; `decision.record` refuses the decision of a run that read the copy."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Sequence
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest

from server.core.datetimes import naive_utc_now
from server.core.per_item_scope import Sent
from tests.integration._per_item_entry import per_item_entry, without_unset
from tests.integration._resources import grant_rows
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
    detail,
    labelled_reads,
    per_item,
    served,
    writes,
)
from tests.integration.test_instructions_plan_per_item import STATED, TAG

if TYPE_CHECKING:
    import httpx

    from tests.integration.per_item_world import PerItemWorld
    from tests.integration.per_item_writes import Writes

# The row x writes after reading the copy `P`, which is kept for x.
KEPT, KEPT_TEXT = "kept-note", "The list price rises four percent next quarter."
# The decision bot w's run writes after reading `P`, stored labelled with it.
DECISION, DECISION_TEXT = "price-decision", "Ship the price list with the export screen."
# The `include_per_item` values a case sends; None sends no field.
SENT: tuple[Sent, ...] = (None, "own", False, True)
# The per-item rows of `eng`: bot w's, labelled with `P`, and x's kept row.
PER_ITEM_ROWS = {*STORED, KEPT}
# The token each reader reads with: l's, and x's writer token, whose sign-in wrote `KEPT`.
READERS = {"l": "l", "x": "xw"}
# What a bulk read of `eng` serves of the per-item rows, by reader and value sent: l, on
# `P`'s list, bot w's rows only when asked; x its own kept row unless sent `false`, and
# w's rows too when asked.
BULK_SERVED: dict[str, dict[Sent, set[str]]] = {
    "l": {None: set(), "own": set(), False: set(), True: set(STORED)},
    "x": {None: {KEPT}, "own": {KEPT}, False: set(), True: PER_ITEM_ROWS},
}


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


async def _kept(made: Writes, **more: Any) -> None:
    """x reads the copy `P`, then writes `KEPT` with `more`, which is kept for x."""
    await made.read(made.w.item_p)
    wrote = await made.ok(KEPT, KEPT_TEXT, **more)
    assert wrote["withheld"]["kept_in"] == {"namespace": ENG, "user_id": "x"}, wrote


def _asked(sent: object) -> dict[str, Any]:
    """The field a request sends for `sent`: none for None."""
    return {} if sent is None else {"include_per_item": sent}


async def _answers(
    w: PerItemWorld, who: str, op: str, *, mcp: bool = True, **fields: Any
) -> list[dict[str, Any]]:
    """`who`'s answers to `op`: over HTTP from this release's Python SDK, and with `mcp` as
    an MCP `loom_op` call too."""
    caller, token = OrgCaller(w.org, w.http), w.tokens[who]
    build = {"X-Loom-SDK": release_build("loom-py")}
    answers = [await caller.http(token, op, build, **fields)]
    if mcp:
        answers.append(await caller.mcp(token, op, **fields))
    return answers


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
        asked = _asked(sent)
        found = await _answers(w, who, "memory.list", namespace=ENG, agent=AGENT, **body, **asked)
        keys = PER_ITEM_ROWS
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


# The keys of the per-item rows by the user each is stored under, which `memory.bulk_get`
# names one at a time.
USERS = {"-": sorted(STORED), "x": [KEPT]}
# The key a link from each per-item row leads to, which no row holds: an exported link
# follows the rows at its ends, so a link stands for the row at its start.
ANCHOR = "anchor"


def _bulk_entries(sent: Sent) -> list[dict[str, Any] | None]:
    """The `include_per_item` entries a bulk read of `eng` sent `sent` may answer, less
    their null fields: unasked, one that counts `P` left out once, whichever rows carry it;
    asked, none, or one that counts nothing left out."""
    if sent is True:
        return [None, without_unset(expected_per_item(True, "admitted", "admitted", 0))]
    rows = "none" if sent is False else "own"
    return [without_unset(expected_per_item(sent, "none", rows, 1))]


async def _linked(w: PerItemWorld) -> None:
    """x's typed links from each per-item row to `ANCHOR`."""
    for key in sorted(PER_ITEM_ROWS):
        body = {"namespace": ENG, "from_key": key, "to_key": ANCHOR, "relation": "related_to"}
        await w.ok("xw", "memory.link", body)


async def _bulk_reads(
    w: PerItemWorld, who: str, sent: Sent
) -> list[tuple[str, set[str], list[dict[str, Any]]]]:
    """`who`'s bulk reads of `eng` sent `sent`: by read, the keys it served and its
    answers. `memory.keys` and `memory.bulk_get` are served over HTTP alone, the second
    one call per user; `memory.export_evidence` over MCP too, its links naming the rows
    it served."""

    async def answers(op: str, *, mcp: bool = False, **fields: Any) -> list[dict[str, Any]]:
        return await _answers(w, who, op, mcp=mcp, namespace=ENG, **fields, **_asked(sent))

    (keyed,) = await answers("memory.keys")
    got = [
        answer
        for user, keys in USERS.items()
        for answer in await answers("memory.bulk_get", agent=AGENT, user_id=user, memory_keys=keys)
    ]
    reads = [
        ("memory.keys", {k["memory_key"] for k in keyed.get("keys", [])}, [keyed]),
        ("memory.bulk_get", {key for answer in got for key in answer.get("results", {})}, got),
    ]
    exported = await answers("memory.export_evidence", mcp=True, kind="edges")
    for how, answer in zip(("HTTP", "MCP"), exported, strict=True):
        linked = {e["from_key"] for e in answer.get("edges", [])}
        reads.append((f"memory.export_evidence over {how}", linked, [answer]))
    return reads


async def test_each_bulk_read_serves_labelled_rows_only_when_asked(
    writes: Writes,  # noqa: F811
) -> None:
    """Bot w's rows carry `P`, whose list names x and l, x's row written after reading `P`
    is kept for x, and x links each of them to a key no row holds. Fails when
    `memory.keys` or `memory.bulk_get` over HTTP, or the links `memory.export_evidence`
    exports over HTTP or MCP, sent each `include_per_item` value or none, serve l or x
    other rows than `BULK_SERVED` names, or an answer counts other than `P` once where it
    leaves rows out, or anything when asked."""
    w = writes.w
    await _kept(writes)
    await _linked(w)
    for who, token in READERS.items():
        for sent in SENT:
            for read, keys, answers in await _bulk_reads(w, token, sent):
                assert keys & PER_ITEM_ROWS == BULK_SERVED[who][sent], (who, sent, read, keys)
                for answer in answers:
                    entry = per_item_entry(answer, unset_dropped=True)
                    assert entry in _bulk_entries(sent), (who, sent, read, entry)


async def test_a_snapshot_holds_labelled_rows_only_when_asked(
    writes: Writes,  # noqa: F811
    mint_test_token: Callable[..., str],
) -> None:
    """l and x administer `eng`, as a snapshot asks, each with an admin token of a sign-in
    of their own. Fails when `namespace.snapshot`, sent each `include_per_item` value or
    none, holds l or x other per-item rows than `BULK_SERVED` names, or counts other than
    `P` once where it leaves rows out, or anything when asked."""
    w = writes.w
    await _kept(writes)
    granted = {"status": "active", "granted_at": naive_utc_now(), "granted_by": "ops"}
    admin = {"org": w.org, "namespace": ENG, "role": "admin", "version": 3, "revoked_at": None}
    await grant_rows(w.store, [{**admin, **granted, "subject": who} for who in READERS])
    for who in READERS:
        w.tokens[f"{who}a"] = mint_test_token(
            org=w.org,
            namespaces=["*"],
            roles=["writer", "admin"],
            subject=who,
            is_service_account=False,
            session_id=f"s-{uuid4().hex[:8]}",
            first_party=True,
        )
    for who in READERS:
        for sent in SENT:
            (snap,) = await _answers(
                w, f"{who}a", "namespace.snapshot", mcp=False, namespace=ENG, **_asked(sent)
            )
            held = {m["memory_key"] for m in snap.get("labelled_memories", [])}
            entry = per_item_entry(snap, unset_dropped=True)
            assert held == BULK_SERVED[who][sent], (who, sent, held)
            assert entry in _bulk_entries(sent), (who, sent, entry)


# The file x's kept row and bot w's decision name.
PATH = "src/pricing/quote.py"
# What a file's read serves of x's kept row and w's decision, by reader and value sent:
# neither unasked, the caller's own under `own`, what the caller's check admits when asked.
FILE_SERVED: dict[str, dict[Sent, set[str]]] = {
    "l": {None: set(), "own": set(), False: set(), True: {DECISION}},
    "x": {None: set(), "own": {KEPT}, False: set(), True: {KEPT, DECISION}},
}


async def test_a_files_read_serves_its_per_item_rows_only_when_asked(
    writes: Writes,  # noqa: F811
) -> None:
    """x's kept row and the decision w's run wrote after reading `P`, labelled with it,
    name one file. Fails when `memory.for_file` of it over HTTP or MCP, sent each
    `include_per_item` value or none, serves l or x other of those rows than `FILE_SERVED`
    names."""
    w = writes.w
    await _kept(writes, files=[PATH])
    decision: dict[str, Any] = {"memory_type": "decision", "files": [PATH]}
    await writes.bot_wrote(
        "file-decision", DECISION, DECISION_TEXT, wait_for_verdict=True, **decision
    )
    for who, token in READERS.items():
        for sent in SENT:
            for answer in await _answers(
                w, token, "memory.for_file", namespace=ENG, path=PATH, **_asked(sent)
            ):
                hits = {hit["memory_key"] for hit in answer.get("hits", [])}
                assert hits & {KEPT, DECISION} == FILE_SERVED[who][sent], (who, sent, hits)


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
            for sent in SENT:
                asked = _asked(sent)
                for answer in await _answers(w, who, op, namespace=ENG, **fields, **asked):
                    said = json.dumps(answer)
                    assert not [t for t in texts if t in said], (who, op, sent, said[:600])
                    ignored = "include_per_item" in (answer.get("ignored_args") or ())
                    assert ignored is bool(asked), (who, op, sent, answer.get("ignored_args"))
                    assert per_item_entry(answer) is None, (who, op, sent, answer)
                    if op == "memory.instructions_plan" and who == "x":
                        named = {r["key"] for r in answer.get("restricted") or ()}
                        assert set(STORED) <= named, (sent, named)


# A repository Loom does not index, and the pull request of it a run links itself to.
REMOTE, REPO, PR = "https://github.com/acme/widgets.git", "github.com/acme/widgets", 7
# The decision bot w records in a run that read nothing per-item, and the one it records in
# a run that read `P`, drawn from it: the scenario, reasoning and outcome of each.
PLAIN = {
    "scenario": "Where the export screen lists prices",
    "reasoning": "Buyers compare plans on one page.",
    "outcome": "List every plan's price on the export screen",
}
DRAWN = {
    "scenario": "How far the list price moves next quarter",
    "reasoning": "The supplier contract allows one change a quarter.",
    "outcome": "Raise the list price by the supplier's whole increase",
}


@pytest.fixture
def unindexed() -> Iterator[None]:
    """A registry read that lists no repository: a pull request's block then reads the
    runs that linked themselves to it."""
    from server.code.domain.index.repos import set_registry_repos

    set_registry_repos([], frozenset())
    yield
    set_registry_repos([], frozenset())


async def _linked_run(w: PerItemWorld) -> str:
    """A run of bot w on `REMOTE`, linked to `PR`: its id."""
    begun = {"namespace": ENG, "agent": AGENT, "goal": "Publish the price list."}
    begun |= {"repo": REMOTE, "branch": "price-list"}
    run = str((await w.ok("wr", "run.begin", begun))["run_id"])
    linked = await w.ok("wr", "run.progress", {"namespace": ENG, "run_id": run, "pr_number": PR})
    assert not linked.get("skipped"), linked
    return run


async def _recorded(w: PerItemWorld, run: str, decision: dict[str, str]) -> httpx.Response:
    """Bot w's `decision.record` of `decision` into `eng` in its run `run`, which the call
    names and its header claims."""
    body = {"org": w.org, "namespace": ENG, "agent": AGENT, "run_id": run, "category": "pricing"}
    sent = {"Authorization": f"Bearer {w.tokens['wr']}", "X-Loom-Run-Id": run}
    return await w.http.post("/v1/decision.record", json={**body, **decision}, headers=sent)


@pytest.mark.usefixtures("unindexed")
async def test_a_pr_block_lists_a_plain_decision_and_none_drawn_from_a_copy(
    writes: Writes,  # noqa: F811
) -> None:
    """Two runs of bot w link themselves to one pull request. One that read nothing
    per-item records a decision; `decision.record` refuses the decision of one that read
    `P` 422 `derived_from_mirror`, since a decision is served to every reader of its
    namespace and rendered into pull requests. Fails when `decision.record` takes the
    drawn decision, or when the pull request's block, sent each `include_per_item` value
    or none, lists l or x over HTTP or MCP another decision than the plain one or holds
    the drawn one's words."""
    w = writes.w
    plain = await _recorded(w, await _linked_run(w), PLAIN)
    assert plain.status_code == 200, plain.text[:400]
    run = await _linked_run(w)
    await writes.bot_run(run, w.item_p)
    drawn = await _recorded(w, run, DRAWN)
    assert drawn.status_code == 422, drawn.text[:400]
    assert detail(drawn)["reason"] == "derived_from_mirror", drawn.text[:400]
    shown = [plain.json()["memory_key"]]
    for who in ("l", "x"):
        for sent in SENT:
            block = {"namespace": ENG, "repo": REPO, "pr_number": PR, **_asked(sent)}
            for answer in await _answers(w, who, "decision.pr_block", **block):
                said = json.dumps(answer)
                listed = [d["key"] for d in answer.get("decisions", [])]
                assert listed == shown, (who, sent, said[:600])
                assert not [t for t in DRAWN.values() if t in said], (who, sent, said[:600])
