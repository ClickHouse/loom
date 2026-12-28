"""A kept revision of a shared row leaves the shared version as it was for every other
reader, in this process over HTTP (`per_item_writes`): x read the copy `P`, whose list
names x and l, and writes into `eng`, which r reads too.

The shared version is written first, by x before any read, under `-` or under x's own
user. x's next write of the key is kept: it is stored beside the shared version, which the
answer names (`shared_unchanged`), r keeps reading the shared one, and x reads the kept one
by key, by id and in a list, which names the key once, as `memory.keys` does. A delete by
x served the kept version removes it alone. A second kept write under `-`, from a session
of x's that read another item, replaces x's kept version and carries both items. x's
compare-and-set naming the kept version revises it and stays kept; naming the shared
version, it is x's newer kept version, or, from a session of x's that read nothing, the
key's current version for every reader, with x's kept version left live. A
compare-and-set filed under x's user is matched against the version x read under the user
it named. r's compare-and-set is held to the shared version, the only one r is served.
The same revision sent `labelled` becomes the key's one current version, which r reads
none of.

A document and a working-memory block take the same sides: x's kept `knowledge.upsert`
leaves the shared document served to r, and bot w's later upsert from outside Loom revises
the shared one and leaves x's; x's kept block stands beside the shared one until x deletes
it, which leaves the shared block.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.core.hashing import served_content_sha256
from tests.integration._resources import grant_rows
from tests.integration.per_item_writes import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    R1,
    SHADOW,
    Writes,
    kept_entries,
    labelled_reads,
    per_item,
    served,
    writes,
)

pytestmark = pytest.mark.asyncio

SHARED = "Invoices close on the third working day."
KEPT = "Invoices close on the fifth working day this quarter."


async def _value(ws: Writes, who: str, key: str, **more: Any) -> str | None:
    """The value `who`'s `memory.get` of `key` in `eng` serves, None for none."""
    body = {"namespace": ENG, "agent": AGENT, "memory_key": key, **more}
    got = await ws.w.ok(who, "memory.get", body)
    return str(got["value"]) if got["found"] else None


async def _kept_beside_shared(ws: Writes, key: str, user: str) -> dict[str, Any]:
    """The shared version of `key` under `user`, written before x reads `P`, then x's kept
    write of it under the same user, which a kept row moves to x's own; the shared write's
    answer."""
    more = {} if user == "-" else {"user_id": user}
    shared = await ws.ok(key, SHARED, **more)
    await ws.read(ws.w.item_p)
    kept = await ws.ok(key, KEPT, **more)
    held = kept["withheld"]
    assert held["reason"] == "derived_from_mirror", kept
    assert held["shared_unchanged"] == {"memory_id": shared["memory_id"], "key": key}
    return shared


async def _sides(ws: Writes, key: str) -> list[tuple[str, str, str, bool]]:
    """The key's live rows: namespace, user, value and whether its label holds a kept entry."""
    rows = await ws.heads(key)
    return sorted(
        (r["namespace"], r["user_id"], r["value"], bool(kept_entries(r["entries"]))) for r in rows
    )


@pytest.mark.parametrize("user", ["-", "x"])
async def test_a_kept_write_leaves_the_shared_version_for_every_other_reader(
    writes: Writes,  # noqa: F811
    user: str,
) -> None:
    await _kept_beside_shared(writes, "close", user)
    assert await _sides(writes, "close") == sorted(
        [(ENG, user, SHARED, False), (SHADOW, "x", KEPT, True)]
    )
    assert await _value(writes, "xw", "close", user_id="x") == KEPT
    for who in ("l", "r"):
        assert await _value(writes, who, "close", user_id=user) == SHARED, who


@pytest.mark.parametrize("user", ["-", "x"])
async def test_a_delete_served_the_kept_version_removes_it_alone(
    writes: Writes,  # noqa: F811
    user: str,
) -> None:
    await _kept_beside_shared(writes, "close", user)
    body = {"namespace": ENG, "agent": AGENT, "memory_key": "close", "user_id": "x"}
    assert (await writes.w.ok("xw", "memory.delete", body))["tombstoned"]
    assert await _sides(writes, "close") == [(ENG, user, SHARED, False)]
    assert await _value(writes, "r", "close", user_id=user) == SHARED


async def test_x_reads_the_kept_version_by_id_and_lists_the_key_once(
    writes: Writes,  # noqa: F811
) -> None:
    """The kept version is a revision of the shared one's memory, under one identity: one
    memory id, read by each reader as the version it is served, and a list of that
    identity serves x the kept version alone and counts the key once."""
    shared = await _kept_beside_shared(writes, "close", "x")
    for who, value in (("xw", KEPT), ("r", SHARED)):
        got = await writes.w.ok(who, "memory.get_by_id", {"memory_id": shared["memory_id"]})
        assert (got["found"], got["value"]) == (True, value), who
        body = {"namespace": ENG, "agent": AGENT, "user_id": "x"}
        listed = await writes.w.ok(who, "memory.list", body)
        assert [e["value"] for e in listed["entries"] if e["memory_key"] == "close"] == [value]
        counted = await writes.w.ok(who, "memory.list", {**body, "count_only": True})
        assert counted["total"] == 1, who


async def test_memory_keys_names_a_key_once_beside_its_kept_version(
    writes: Writes,  # noqa: F811
) -> None:
    """x's kept version under the shadow and the shared one under x's user are two live
    rows of one identity and key: x's `memory.keys` names the key once, as r's does."""
    await _kept_beside_shared(writes, "close", "x")
    for who in ("xw", "r"):
        got = await writes.w.ok(who, "memory.keys", {"namespace": ENG})
        named = [(k["user_id"], k["memory_key"]) for k in got["keys"]]
        assert named.count(("x", "close")) == 1, (who, named)


async def test_a_second_kept_write_keeps_the_items_of_the_kept_version_it_replaces(
    writes: Writes,  # noqa: F811
    mint_test_token: Any,
) -> None:
    """Two kept writes under `-` from x's sessions that read different items: both are
    filed under x's user, and the second replaces the first there, so its row carries
    both items."""
    w = writes.w
    await writes.read(w.item_p)
    await writes.ok("close", KEPT)
    w.tokens["x2"] = mint_test_token(
        org=w.org,
        namespaces=[ENG, R1],
        roles=["writer"],
        subject="x",
        is_service_account=False,
        session_id="s-x-second",
        first_party=True,
    )
    await writes.read(w.item_q, key="wid:ses:s-x-second")
    body = {"namespace": ENG, "agent": AGENT, "memory_key": "close"}
    out = await w.ok("x2", "memory.set", {**body, "value": f"{KEPT} Again."})
    assert out["withheld"]["kept_in"] == {"namespace": ENG, "user_id": "x"}, out
    (head,) = await writes.heads("close")
    assert (head["user_id"], head["value"]) == ("x", f"{KEPT} Again."), head
    assert await writes.items_of(int(head["item_set_id"])) == {w.item_p, w.item_q}


async def test_rs_compare_and_set_is_held_to_the_shared_version(
    writes: Writes,  # noqa: F811
    mint_test_token: Any,
) -> None:
    """r, given write access, is served the shared version alone: naming the kept
    version's hash is a stale compare, and naming the shared one revises it and leaves x's
    kept version as it was."""
    w = writes.w
    granted = {"status": "active", "granted_at": naive_utc_now(), "granted_by": "ops"}
    row = {"org": w.org, "namespace": ENG, "subject": "r", "role": "writer", "version": 2}
    await grant_rows(w.store, [{**row, **granted, "revoked_at": None}])
    w.tokens["rw"] = mint_test_token(
        org=w.org,
        namespaces=[ENG, R1],
        roles=["writer"],
        subject="r",
        is_service_account=False,
        session_id="s-r-writer",
        first_party=True,
    )
    await _kept_beside_shared(writes, "close", "-")
    body = {"namespace": ENG, "agent": AGENT, "memory_key": "close"}
    stale = await w.http.post(
        "/v1/memory.set",
        json={
            "org": w.org,
            **body,
            "value": f"{SHARED} From r.",
            "if_match_sha256": served_content_sha256(KEPT),
        },
        headers={"Authorization": f"Bearer {w.tokens['rw']}"},
    )
    assert stale.status_code == 409, stale.text
    changed = {
        **body,
        "value": f"{SHARED} From r.",
        "if_match_sha256": served_content_sha256(SHARED),
    }
    await w.ok("rw", "memory.set", changed)
    assert await _sides(writes, "close") == sorted(
        [(ENG, "-", f"{SHARED} From r.", False), (SHADOW, "x", KEPT, True)]
    )
    assert await _value(writes, "xw", "close", user_id="x") == KEPT


async def test_a_second_write_and_a_compare_and_set_of_the_kept_version_stay_kept(
    writes: Writes,  # noqa: F811
) -> None:
    await _kept_beside_shared(writes, "close", "x")
    await writes.ok("close", f"{KEPT} Again.", user_id="x")
    out = await writes.ok(
        "close",
        f"{KEPT} Checked.",
        user_id="x",
        if_match_sha256=served_content_sha256(f"{KEPT} Again."),
    )
    assert out["withheld"]["reason"] == "derived_from_mirror", out
    assert await _sides(writes, "close") == sorted(
        [(ENG, "x", SHARED, False), (SHADOW, "x", f"{KEPT} Checked.", True)]
    )
    assert await _value(writes, "r", "close", user_id="x") == SHARED


async def test_a_compare_and_set_naming_the_shared_version_attributed_is_a_newer_kept_one(
    writes: Writes,  # noqa: F811
) -> None:
    await _kept_beside_shared(writes, "close", "x")
    await writes.ok(
        "close", f"{SHARED} Moved.", user_id="x", if_match_sha256=served_content_sha256(SHARED)
    )
    assert await _sides(writes, "close") == sorted(
        [(ENG, "x", SHARED, False), (SHADOW, "x", f"{SHARED} Moved.", True)]
    )
    assert await _value(writes, "r", "close", user_id="x") == SHARED


async def test_a_compare_and_set_filed_under_x_checks_the_version_read_under_the_user_named(
    writes: Writes,  # noqa: F811
) -> None:
    """The shared version under `-`, and x's write after reading `P` naming `-`: x's own
    reads file it under x's user, where the key holds nothing, and its hash is matched
    against the version x read under `-`. Naming that version stores x's kept version
    beside it; `absent` is refused 409."""
    shared = await writes.ok("close", SHARED)
    await writes.read(writes.w.item_p)
    refused = await writes.set("close", KEPT, if_match_sha256="absent")
    assert refused.status_code == 409, refused.text
    out = await writes.ok("close", KEPT, if_match_sha256=served_content_sha256(SHARED))
    held = out["withheld"]
    assert held["shared_unchanged"] == {"memory_id": shared["memory_id"], "key": "close"}, out
    assert await _sides(writes, "close") == sorted(
        [(ENG, "-", SHARED, False), (SHADOW, "x", KEPT, True)]
    )
    assert await _value(writes, "r", "close") == SHARED


async def test_a_compare_and_set_naming_the_shared_version_unattributed_revises_it_for_all(
    writes: Writes,  # noqa: F811
    mint_test_token: Any,
) -> None:
    """From a session of x's that read nothing, the write names the shared version's hash:
    it is the key's current version for every reader, and x's kept version stays live."""
    w = writes.w
    await _kept_beside_shared(writes, "close", "x")
    w.tokens["x2"] = mint_test_token(
        org=w.org,
        namespaces=[ENG, R1],
        roles=["writer"],
        subject="x",
        is_service_account=False,
        session_id="s-x-second",
        first_party=True,
    )
    body = {"namespace": ENG, "agent": AGENT, "memory_key": "close", "user_id": "x"}
    out = await w.ok(
        "x2",
        "memory.set",
        {**body, "value": f"{SHARED} Revised.", "if_match_sha256": served_content_sha256(SHARED)},
    )
    assert out["withheld"] is None, out
    assert await _sides(writes, "close") == sorted(
        [(ENG, "x", f"{SHARED} Revised.", False), (SHADOW, "x", KEPT, True)]
    )
    assert await _value(writes, "r", "close", user_id="x") == f"{SHARED} Revised."


async def test_the_same_revision_sent_labelled_is_the_keys_one_current_version(
    writes: Writes,  # noqa: F811
) -> None:
    await _kept_beside_shared(writes, "close", "x")
    out = await writes.ok("close", f"{KEPT} Shared.", user_id="x", per_item_outcome="labelled")
    # r reads `eng` and `P`'s list leaves r out.
    assert (out["withheld"], out["withheld_from_readers"]) == (None, 1), out
    assert await _sides(writes, "close") == [(SHADOW, "x", f"{KEPT} Shared.", False)]
    # x wrote the row, so a read that asks for no per-item rows serves it to x alone
    # (`client_build.EARLIER_AUTOMATIC_READS`): l and r ask for every row their check
    # admits, and `P`'s list decides.
    every = {"user_id": "x", "include_per_item": True}
    assert await _value(writes, "l", "close", **every) == f"{KEPT} Shared."
    assert await _value(writes, "r", "close", **every) is None


DOC = "notes/close.md"


async def _document(ws: Writes, who: str, **more: Any) -> str:
    """The content `who`'s `knowledge.get` of `DOC` in `eng` serves, '' for none."""
    got = await ws.w.ok(who, "knowledge.get", {"namespace": ENG, "source_uri": DOC, **more})
    return str(got["content"]) if got["found"] else ""


async def _documents(ws: Writes) -> list[tuple[str, bool]]:
    """The live documents at `DOC`: namespace, and whether its label holds a kept entry."""
    rows = await ws.w.store.query_all(
        "SELECT namespace, input_namespaces AS entries FROM loom.documents FINAL"
        " WHERE org = {org:String} AND source_uri = {uri:String} AND superseded_at IS NULL"
        " SETTINGS select_sequential_consistency = 1",
        {"org": ws.w.org, "uri": DOC},
    )
    return sorted((r["namespace"], bool(kept_entries(r["entries"]))) for r in rows)


async def test_a_kept_document_stays_beside_the_shared_one_and_a_later_upsert_leaves_it(
    writes: Writes,  # noqa: F811
) -> None:
    w = writes.w
    address = {"namespace": ENG, "source_uri": DOC}
    await w.ok("xw", "knowledge.upsert", {**address, "content": SHARED})
    await writes.read(w.item_p)
    out = await w.ok("xw", "knowledge.upsert", {**address, "content": KEPT})
    assert out["withheld"]["kept_in"] == {"namespace": ENG, "user_id": "x"}, out
    assert await _documents(writes) == [(ENG, False), (SHADOW, True)]
    assert SHARED in await _document(writes, "r")
    # A document names no writer, so a `knowledge.get` that asks for no per-item rows
    # serves none of its caller's own (docs/architecture/access-lists.md, "Which reads
    # serve per-item content"): x asks for every row x's check admits.
    assert KEPT in await _document(writes, "xw", include_per_item=True)
    # Bot w's content comes from outside Loom: no item attributes it.
    later = "Invoices close on the second working day."
    await w.ok("w", "knowledge.upsert", {**address, "content": later, "labels": []})
    assert await _documents(writes) == [(ENG, False), (SHADOW, True)]
    assert later in await _document(writes, "r")


async def _blocks(ws: Writes) -> list[tuple[str, str, bool]]:
    """x's live rows of the block `close`: namespace, content and whether its label holds a
    kept entry."""
    rows = await ws.w.store.query_all(
        "SELECT namespace, content, input_namespaces AS entries"
        " FROM loom.working_memory FINAL"
        " WHERE org = {org:String} AND block_key = 'close' AND user_id = 'x'"
        " AND tombstoned_at IS NULL"
        " SETTINGS select_sequential_consistency = 1",
        {"org": ws.w.org},
    )
    return sorted((r["namespace"], r["content"], bool(kept_entries(r["entries"]))) for r in rows)


async def test_a_kept_block_stands_beside_the_shared_one_until_its_person_deletes_it(
    writes: Writes,  # noqa: F811
) -> None:
    w = writes.w
    block = {"namespace": ENG, "agent": AGENT, "user_id": "x", "block_key": "close"}
    await w.ok("xw", "working_memory.set", {**block, "content": SHARED})
    await writes.read(w.item_p)
    out = await w.ok("xw", "working_memory.set", {**block, "content": KEPT})
    assert out["withheld"]["kept_in"] == {"namespace": ENG, "user_id": "x"}, out
    assert await _blocks(writes) == [(ENG, SHARED, False), (SHADOW, KEPT, True)]
    assert (await w.ok("xw", "working_memory.get", block))["content"] == KEPT
    assert (await w.ok("xw", "working_memory.delete", block))["deleted"]
    assert await _blocks(writes) == [(ENG, SHARED, False)]
    assert (await w.ok("xw", "working_memory.get", block))["content"] == SHARED
