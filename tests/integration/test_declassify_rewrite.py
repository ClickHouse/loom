"""`governance.declassify` rewrites the rows it selects, in this process over HTTP on a
server that requires a token (`test_write_label_rules.served`).

Bot x's run reads `r1`, or `r1` and `r2`, and x writes a memory, a working-memory block and
a document into `notes` citing that run, each stored in the derived shadow under that
label. A person who administers `notes` and the label's namespaces declassifies them:

- a confirm whose selection changed since its dry run is refused `preview_changed` and
  rewrites nothing;
- dropping the label's only namespace moves each row to the target, where a reader of the
  target alone is served it, the document's chunks with it; the audit row and the
  journal's widening record count the rows written;
- dropping one of two namespaces rewrites each selected row in place, the document's
  chunks under its new label, and a block selected by its id leaves another agent's block
  of the same key as it was.

A reviewed confirm of the writes declared complete in no run settles them until the next
one. The cases read the stored rows from ClickHouse, so they skip under the Postgres
authority.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

import pytest

from server.auth.jwt import mint_token
from server.core import governance_journal
from server.core.ch import sequential_reads
from server.knowledge.domain.live_chunks import live_chunk_sql
from server.memory.app import declassify, run_reads
from server.memory.store import declassify as declassify_store
from tests.integration.test_write_label_rules import (  # noqa: F401 — fixture reuse
    NS,
    World,
    X,
    _read,
    labelled_reads,
    served,
    world,
)

pytestmark = pytest.mark.asyncio

SHADOW = f"{NS}~derived"
OP = "governance.declassify"
TEXT = "Standup moved to nine on Mondays."
KEY, BLOCK, DOC = "standup", "standup-notes", "notes/standup.md"
# Each table x writes to: the column that names the row, and its live term.
_HEADS = {
    "loom.memory": ("memory_key", KEY, "tombstoned_at IS NULL"),
    "loom.working_memory": ("block_key", BLOCK, "tombstoned_at IS NULL"),
    "loom.documents": ("source_uri", DOC, "superseded_at IS NULL"),
}


def _person(w: World, *namespaces: str) -> str:
    """A signed-in person's token, admin of `notes` and `namespaces`."""
    return mint_token(
        subject="ops@example.com",
        org=w.org,
        namespaces=[NS, *namespaces],
        roles=["admin"],
        ttl_seconds=600,
        is_service_account=False,
    )


async def _write(w: World, run: str, *read: str) -> None:
    """Bot x's run `run`, which read `read`, and x's memory, block and document in
    `notes`, each citing the run, so each row's label names it."""
    await run_reads.begin(w.org, run, X)
    await _read(w.org, f"run:{run}", X, *read)
    note = {"namespace": NS, "agent": "a", "derived_from_run": run}
    await w.ok(w.x, "memory.set", {**note, "memory_key": KEY, "value": TEXT})
    await w.ok(w.x, "working_memory.set", {**note, "block_key": BLOCK, "content": TEXT})
    doc = {"namespace": NS, "source_uri": DOC, "content": f"# Standup\n\n{TEXT}\n"}
    await w.ok(w.x, "knowledge.upsert", {**doc, "derived_from_run": run})


async def _confirm(w: World, token: str, call: dict[str, Any], dry: dict[str, Any]) -> Any:
    """The confirm of `call`'s dry run `dry`."""
    body = {**call, "dry_run": False, "preview_sha256": dry["preview_sha256"]}
    return await w.op(token, OP, body)


def _names(entries: Sequence[str]) -> list[str]:
    return sorted(str(e).split("#", 1)[0] for e in entries)


async def _heads(w: World, table: str, value: str = "") -> list[tuple[str, list[str], int]]:
    """Each live head of `table` that x wrote (keyed `value` when given): its namespace,
    label namespaces and label set id, by namespace."""
    column, written, live = _HEADS[table]
    rows = await w.store.query_all(
        f"SELECT namespace, input_namespaces, label_set_id FROM {table} FINAL"
        f" WHERE org = {{org:String}} AND {column} = {{v:String}} AND {live}"
        " ORDER BY namespace SETTINGS select_sequential_consistency = 1",
        {"org": w.org, "v": value or written},
    )
    return [
        (str(r["namespace"]), _names(r["input_namespaces"]), int(r["label_set_id"])) for r in rows
    ]


async def _blocks(w: World) -> list[tuple[str, str, list[str]]]:
    """Each live block keyed `BLOCK`: its agent, its id as the selection computes it, and
    its label namespaces, by agent."""
    rows = await w.store.query_all(
        f"SELECT agent, {declassify_store.BLOCK_ID_SQL} AS id, input_namespaces"
        " FROM loom.working_memory FINAL WHERE org = {org:String} AND block_key = {b:String}"
        " AND tombstoned_at IS NULL ORDER BY agent SETTINGS select_sequential_consistency = 1",
        {"org": w.org, "b": BLOCK},
    )
    return [(str(r["agent"]), str(r["id"]), _names(r["input_namespaces"])) for r in rows]


async def _chunk_labels(w: World, namespace: str) -> set[int]:
    """The label set ids of the document's live chunks under `namespace`."""
    rows = await w.store.query_all(
        "SELECT DISTINCT label_set_id FROM loom.chunks WHERE org = {org:String}"
        " AND namespace = {ns:String} AND source_uri = {uri:String} AND "
        + live_chunk_sql(namespace="ns")
        + " SETTINGS select_sequential_consistency = 1",
        {"org": w.org, "ns": namespace, "uri": DOC},
    )
    return {int(r["label_set_id"]) for r in rows}


async def _served(w: World, token: str) -> tuple[bool, bool]:
    """Whether `token` is served the memory, and lists the document."""
    got = await w.ok(token, "memory.get", {"namespace": NS, "agent": "a", "memory_key": KEY})
    listed = await w.ok(token, "knowledge.list", {"namespace": NS})
    return bool(got["found"]), DOC in {d["source_uri"] for d in listed["rows"]}


async def _audited(w: World) -> list[dict[str, Any]]:
    """The subjects of the target's `governance.declassified` audit rows, oldest first."""
    with sequential_reads():
        rows = await w.store.query_all(
            "SELECT subject FROM loom.audit_log WHERE org = {org:String}"
            " AND namespace = {ns:String} AND event_type = 'governance.declassified'"
            " ORDER BY ts",
            {"org": w.org, "ns": NS},
        )
    return [json.loads(r["subject"]) for r in rows]


async def test_a_confirm_moves_each_row_to_the_target_and_records_it(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = world
    monkeypatch.setattr(governance_journal, "outbox_store", lambda: "clickhouse")
    await _write(w, "dc-move", "r1")
    for table in _HEADS:
        assert [h[:2] for h in await _heads(w, table)] == [(SHADOW, ["r1"])], table
    assert await _served(w, w.y) == (False, False)

    person = _person(w, "r1")
    call = {"namespace": NS, "run": "dc-move", "drop_namespaces": ["r1"]}
    dry = await w.ok(person, OP, {**call, "dry_run": True})
    assert (dry["count"], dry["dropped_namespaces"]) == (3, ["r1"]), dry
    titles = {(t["kind"], t["title"]) for t in dry["titles"]}
    assert titles == {("memory", KEY), ("working_memory", BLOCK), ("document", DOC)}

    # A row the run writes after the dry run changes the selection.
    late = {"namespace": NS, "agent": "a", "memory_key": "late", "value": TEXT}
    await w.ok(w.x, "memory.set", {**late, "derived_from_run": "dc-move"})
    stale = await _confirm(w, person, call, dry)
    assert (stale.status_code, stale.json()["detail"]["reason"]) == (409, "preview_changed")
    assert [h[0] for h in await _heads(w, "loom.memory")] == [SHADOW]
    assert await _audited(w) == []

    again = await w.ok(person, OP, {**call, "dry_run": True})
    assert again["count"] == 4, again
    done = (await _confirm(w, person, call, again)).json()
    assert (done["dry_run"], done["declassified"], done["moved_to_target"]) == (False, 4, 4), done

    for table in _HEADS:
        assert await _heads(w, table) == [(NS, [], 0)], table
    assert await _heads(w, "loom.memory", "late") == [(NS, [], 0)]
    assert (await _chunk_labels(w, NS), await _chunk_labels(w, SHADOW)) == ({0}, set())
    assert await _served(w, w.y) == (True, True)

    (audited,) = await _audited(w)
    assert (audited["count"], audited["moved"], audited["dropped"]) == (4, 4, ["r1"])
    assert (audited["run"], audited["reviewed"]) == ("dc-move", False)
    assert audited["preview_sha256"] == again["preview_sha256"]
    # Each row written, by its kind and an id that names no content.
    assert sorted(audited["rows"]) == ["document", "memory", "working_memory"]
    assert sum(len(ids) for ids in audited["rows"].values()) == 4
    with sequential_reads():
        journal = await w.store.query_all(
            "SELECT effect, namespace, body FROM loom.governance_outbox"
            " WHERE org = {org:String} AND kind = {kind:String}",
            {"org": w.org, "kind": OP},
        )
    assert [(r["effect"], r["namespace"]) for r in journal] == [("widening", NS)]
    assert json.loads(journal[0]["body"])["count"] == 4


async def test_a_drop_that_leaves_a_namespace_rewrites_in_place(
    world: World,  # noqa: F811
) -> None:
    w = world
    await _write(w, "dc-keep", "r1", "r2")
    other = {"namespace": NS, "agent": "b", "block_key": BLOCK, "content": TEXT}
    await w.ok(w.x, "working_memory.set", {**other, "derived_from_run": "dc-keep"})
    (doc,) = await _heads(w, "loom.documents")
    assert doc[:2] == (SHADOW, ["r1", "r2"]) and await _chunk_labels(w, SHADOW) == {doc[2]}

    person = _person(w, "r1", "r2")
    drop = {"namespace": NS, "drop_namespaces": ["r1"]}
    listed = await w.ok(person, OP, {**drop, "run": "dc-keep"})
    assert listed["count"] == 4, listed
    # Each agent's block is its own row, under an id that names no part of its key.
    ids = {t["kind"]: t["id"] for t in listed["titles"] if t["kind"] != "working_memory"}
    blocks = [t["id"] for t in listed["titles"] if t["kind"] == "working_memory"]
    (a, _, _), (b, _, _) = before = await _blocks(w)
    assert (a, b) == ("a", "b") and sorted(blocks) == sorted(i for _, i, _ in before)
    assert BLOCK not in blocks and ids["document"] != DOC

    block_a = {"kind": "working_memory", "id": before[0][1]}
    call = {**drop, "items": [block_a, {"kind": "document", "id": ids["document"]}]}
    dry = await w.ok(person, OP, {**call, "dry_run": True})
    assert dry["count"] == 2, dry
    done = (await _confirm(w, person, call, dry)).json()
    assert (done["declassified"], done["moved_to_target"]) == (2, 0), done

    (kept,) = await _heads(w, "loom.documents")
    assert kept[:2] == (SHADOW, ["r2"]) and kept[2] != doc[2]
    assert await _chunk_labels(w, SHADOW) == {kept[2]}
    assert [(agent, names) for agent, _, names in await _blocks(w)] == [
        ("a", ["r2"]),
        ("b", ["r1", "r2"]),
    ]
    assert [h[:2] for h in await _heads(w, "loom.memory")] == [(SHADOW, ["r1", "r2"])]


async def test_a_reviewed_confirm_settles_the_writes_of_no_run_until_the_next(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # On one server a write's audit row lands within its flush window, before the review
    # that follows reads it: the review need not leave out the last minute's writes.
    monkeypatch.setattr(declassify, "LANDED_S", 0)
    w = world
    flags = {"declares_derivation": True}
    declares = mint_token("sa:d", w.org, [NS], ["writer"], ttl_seconds=600, bot_flags=flags)

    async def declared(key: str) -> None:
        body = {"namespace": NS, "agent": "a", "memory_key": key, "value": f"{key}: {TEXT}"}
        complete = {"labels": [], "derived_from_complete": True}
        wrote = await w.ok(declares, "memory.set", {**body, **complete})
        assert wrote["input_namespaces"] == [], wrote

    await declared("first")
    person = _person(w)
    view = {"namespace": NS, "view": "declared_complete"}
    listed = await w.ok(person, "governance.labelled_list", view)
    assert [(d["run"], d["title"]) for d in listed["declared"]] == [("", "first")], listed

    call = {"namespace": NS, "run": "", "reviewed": True}
    dry = await w.ok(person, OP, {**call, "dry_run": True})
    assert dry["count"] == 1, dry
    done = (await _confirm(w, person, call, dry)).json()
    assert (done["count"], done["declassified"]) == (1, 0), done
    (audited,) = await _audited(w)
    assert (audited["run"], audited["reviewed"], audited["count"]) == ("", True, 1)
    assert audited["reviewed_through"].endswith("Z"), audited
    assert (await w.ok(person, OP, {**call, "dry_run": True}))["count"] == 0

    await declared("second")
    assert (await w.ok(person, OP, {**call, "dry_run": True}))["count"] == 1
