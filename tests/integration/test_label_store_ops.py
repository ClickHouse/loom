"""Each op that stores content labels what it stores, in this process over HTTP on a server
that requires a token (`test_write_label_rules.served`).

A bot whose run read `r1`, a namespace a reader of the target cannot read, calls each op
of `label_store_cases.STORE_CASES` into the target: the head row is stored in the target's
derived shadow with `r1` in its label, every row stored beside it (embeddings, chunks)
carries the head's label set, the answer says so, and a person who reads the target and
`r1` is served the head where a person who reads the target alone is not. A bulk write
labels each entry on its own: an entry that declares `labels` is stored under them, and
one that declares nothing after reading nothing, one whose label is too wide or one that
cites a run the writer may not cite is refused alone; an unreadable run record refuses
the whole call before any write. An import proves its entries' labels with
`labels_applied`, and its dry run answers each entry as the real run does. When the bot's
run also read a mirrored copy, each op stores the head labelled with the copy's item set,
and answers it withheld from the readers its list leaves out, with no place it is kept, as
a writer with no person's. The cases read the stored rows from ClickHouse, so they skip
under the Postgres authority.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

import pytest

from server.core import label_scope
from server.core.label_scope import ItemRef
from server.knowledge.domain.access_list import AccessList
from server.memory.app import run_reads
from server.memory.domain.import_keys import import_key
from server.memory.domain.run_reads import ITEM
from server.settings import settings
from tests.integration import _mirrored_copy
from tests.integration.label_store_cases import AGENT, STORE_CASES, TEXT, StoreCase
from tests.integration.test_write_label_rules import (  # noqa: F401 — fixture reuse
    NS,
    World,
    X,
    _read,
    served,
    world,
)

pytestmark = pytest.mark.asyncio

R1 = "r1"
SHADOW = f"{NS}~derived"
# The tables of the rows a head of each table stores beside it, found by the head's key,
# each with whether its read takes FINAL: `loom.chunks` is a plain MergeTree, which refuses
# it, and a write inserts its chunks once.
DEPENDENTS = {
    "loom.memory": (("loom.memory_embeddings", True),),
    "loom.documents": (("loom.chunks", False),),
}
# The head tables a case leaves a tombstone in: a block alone (`_live`). No case retires a
# memory row, so a read of `loom.memory` returns a tombstoned row too.
TOMBSTONED = frozenset({"loom.working_memory"})


async def _run_read_r1(w: World, run: str) -> dict[str, str]:
    """Bot x's run `run`, which read `r1`; the header that names it."""
    await run_reads.begin(w.org, run, X)
    await _read(w.org, f"run:{run}", X, R1)
    return {"X-Loom-Run-Id": run}


async def _run_read_item(w: World, run: str) -> tuple[dict[str, str], ItemRef]:
    """Bot x's run `run`, which read `r1` and a mirrored copy of the target whose list
    names p1 alone; the header that names it, and the copy."""
    copy = await _mirrored_copy.install(
        w.org, NS, "# Pricing\n\nThe price list.\n", AccessList(emails=("p1@example.com",))
    )
    sent = await _run_read_r1(w, run)
    ident = run_reads.Ident(actor=X.subject)
    row = run_reads._row(w.org, f"run:{run}", ITEM, copy.mirror, 0, "", X, ident, item=copy.uri)
    await run_reads.store.insert([row])
    return sent, ItemRef(copy.mirror, copy.uri)


async def _item_sets(w: World, label_sets: Sequence[int]) -> set[int]:
    """The item set each of `label_sets` of the target's shadow carries."""
    rows = await w.store.query_all(
        "SELECT item_set_id FROM loom.label_sets FINAL"
        " WHERE org = {org:String} AND namespace = {shadow:String}"
        " AND label_set_id IN {ids:Array(UInt64)}"
        " SETTINGS select_sequential_consistency = 1",
        {"org": w.org, "shadow": SHADOW, "ids": list(label_sets)},
    )
    return {int(r["item_set_id"]) for r in rows}


def _live(table: str) -> str:
    """The condition that leaves out a tombstone of `table`: a block a write moves into
    the shadow leaves one under the target."""
    return " AND tombstoned_at IS NULL" if table in TOMBSTONED else ""


async def _heads(w: World, table: str, column: str, value: str) -> list[tuple[str, list[str]]]:
    """The namespace and label (without incarnations) of each live stored row of `table`
    whose `column` is `value`."""
    rows = await w.store.query_all(
        f"SELECT namespace, input_namespaces FROM {table} FINAL"
        f" WHERE org = {{org:String}} AND {column} = {{v:String}}{_live(table)}"
        " SETTINGS select_sequential_consistency = 1",
        {"org": w.org, "v": value},
    )
    return [(str(r["namespace"]), _names(r["input_namespaces"])) for r in rows]


def _names(entries: Sequence[str]) -> list[str]:
    return sorted(str(e).split("#", 1)[0] for e in entries)


async def _label_sets(
    w: World, table: str, column: str, value: str, *, final: bool = True
) -> list[int]:
    """The label set of each live stored row of `table` whose `column` is `value`, read
    with FINAL when `final`."""
    rows = await w.store.query_all(
        f"SELECT label_set_id FROM {table}{' FINAL' if final else ''}"
        f" WHERE org = {{org:String}} AND {column} = {{v:String}}{_live(table)}"
        " SETTINGS select_sequential_consistency = 1",
        {"org": w.org, "v": value},
    )
    return [int(r["label_set_id"]) for r in rows]


async def _before(w: World, case: StoreCase) -> None:
    """The calls `case` builds on, made before the run's read and declared as content from
    outside Loom, so they store what x is served: x does not read `r1`, and reads a block
    its run's read labelled as missing, where a replace finds nothing to revise."""
    for op, body in case.before:
        await w.ok(w.x, op, {"namespace": NS, **body, "labels": []})


async def _served(w: World, token: str, case: StoreCase) -> bool:
    """Whether a read by `token` of the target serves the head `case` stores."""
    if case.table == "loom.documents":
        listed = await w.ok(token, "knowledge.list", {"namespace": NS})
        return case.value in {d["source_uri"] for d in listed["rows"]}
    op = "memory.get" if case.table == "loom.memory" else "working_memory.get"
    got = await w.ok(token, op, {"namespace": NS, "agent": AGENT, case.column: case.value})
    return bool(got["found"])


@pytest.mark.parametrize("op", sorted(STORE_CASES))
async def test_a_bots_write_after_a_restricted_read_is_stored_labelled(
    world: World,  # noqa: F811
    mint_test_token: Any,
    op: str,
) -> None:
    w, case = world, STORE_CASES[op]
    await _before(w, case)
    sent = await _run_read_r1(w, f"store-{op.replace('.', '-')}")
    reply = await w.ok(w.x, op, {"namespace": NS, **case.body}, **sent)
    answer = case.answer(reply)
    assert (answer["label_checked"], answer["input_namespaces"]) == (True, [R1]), reply
    assert await _heads(w, case.table, case.column, case.value) == [(SHADOW, [R1])]
    (head_set,) = await _label_sets(w, case.table, case.column, case.value)
    assert head_set > 0
    for table, final in DEPENDENTS.get(case.table, ()):
        stored = await _label_sets(w, table, case.column, case.value, final=final)
        assert stored and set(stored) == {head_set}, (table, head_set, stored)
    # p2, a person who reads the target and not `r1`.
    p2 = mint_test_token(
        org=w.org,
        namespaces=[NS],
        roles=["viewer"],
        subject="p2",
        is_service_account=False,
        session_id=f"s-{uuid.uuid4().hex[:8]}",
        first_party=True,
    )
    assert await _served(w, w.p1, case)
    assert not await _served(w, p2, case)


@pytest.mark.parametrize("op", sorted(STORE_CASES))
async def test_a_bots_write_after_an_item_read_carries_the_item(
    world: World,  # noqa: F811
    op: str,
) -> None:
    w, case = world, STORE_CASES[op]
    await _before(w, case)
    sent, item = await _run_read_item(w, f"item-{op.replace('.', '-')}")
    reply = await w.ok(w.x, op, {"namespace": NS, **case.body}, **sent)
    answer = case.answer(reply)
    held = case.stored(reply)["withheld"]
    assert (held["reason"], held["kept_in"]) == ("derived_from_mirror", None), reply
    assert answer["input_namespaces"] == [R1]
    assert await _heads(w, case.table, case.column, case.value) == [(SHADOW, [R1])]
    head_sets = await _label_sets(w, case.table, case.column, case.value)
    assert await _item_sets(w, head_sets) == {label_scope.item_set_id([item])}


async def test_each_entry_of_a_bulk_add_is_labelled_on_its_own(
    world: World,  # noqa: F811
) -> None:
    w = world
    entries = [
        {"source_uri": "notes/declared.md", "content": "# Declared\n\nFrom r1.\n", "labels": [R1]},
        {"source_uri": "notes/plain.md", "content": "# Plain\n\nFrom nowhere.\n"},
    ]
    reply = await w.ok(w.x, "knowledge.bulk_add", {"namespace": NS, "entries": entries})
    declared, plain = reply["outcomes"]
    assert (declared["written"], declared["label_checked"]) == (True, True), reply
    assert declared["input_namespaces"] == [R1]
    # A bot's entry that declares nothing after reading nothing is refused alone.
    assert (plain["written"], plain["outcome"]) == (False, "refused"), reply
    assert (plain["refused"]["code"], plain["refused"]["reason"]) == (
        "VALIDATION_FAILED",
        "derivation_required",
    )
    assert "label_unchecked_reason" not in plain
    assert await _heads(w, "loom.documents", "source_uri", "notes/declared.md") == [(SHADOW, [R1])]
    assert await _heads(w, "loom.documents", "source_uri", "notes/plain.md") == []


async def test_an_entry_its_label_refuses_is_refused_alone(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = world
    monkeypatch.setattr(settings, "write_label_max_namespaces", 1)
    entries = [
        {"memory_key": "wide", "value": "From two places.", "labels": [R1, "r2"]},
        {"memory_key": "unknown", "value": "From a run.", "derived_from_run": "never-begun"},
        {"memory_key": "kept", "value": "From outside.", "labels": []},
    ]
    reply = await w.ok(
        w.x, "memory.bulk_set", {"namespace": NS, "agent": AGENT, "entries": entries}
    )
    got = [(r["memory_key"], r["version"] > 0, r["conflict_verdict"]) for r in reply["written"]]
    # The stored entry is checked against the rows close to it and finds none: `clear`.
    assert got == [
        ("wide", False, "label_too_wide"),
        ("unknown", False, "derivation_unknown"),
        ("kept", True, "clear"),
    ], reply
    assert await _heads(w, "loom.memory", "memory_key", "wide") == []
    assert await _heads(w, "loom.memory", "memory_key", "kept") == [(NS, [])]


async def test_an_unreadable_run_record_refuses_the_whole_call(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = world

    async def unreadable(*_: Any, **__: Any) -> Any:
        raise run_reads.RunReadsUnavailable("down")

    sent = await _run_read_r1(w, "store-unreadable")
    # The read of a run's record that every label read makes (`marked_reads` through it).
    monkeypatch.setattr(run_reads, "label_reads", unreadable)
    entries = [{"memory_key": "first", "value": TEXT}, {"memory_key": "second", "value": TEXT}]
    r = await w.op(
        w.x, "memory.bulk_set", {"namespace": NS, "agent": AGENT, "entries": entries}, **sent
    )
    assert (r.status_code, r.json()["detail"]["reason"]) == (503, "derivation_pending"), r.text
    assert await _heads(w, "loom.memory", "memory_key", "first") == []


async def test_an_import_answers_how_many_entries_labels_it_applied(
    world: World,  # noqa: F811
    mint_test_token: Any,
) -> None:
    w = world
    declared, external, undeclared = "Seen in r1.", "Seen outside Loom.", "Seen somewhere."
    body = {
        "namespace": NS,
        "agent": AGENT,
        "entries": [
            {"value": declared, "labels": [R1]},
            {"value": external, "labels": []},
            {"value": undeclared},
        ],
    }
    dry = await w.ok(w.x, "memory.import", {**body, "dry_run": True})
    assert (dry["dry_run"], dry["labels_applied"]) == (True, 2), dry
    assert await _heads(w, "loom.memory", "memory_key", import_key(declared)) == []
    out = await w.ok(w.x, "memory.import", body)
    assert out["labels_applied"] == 2
    # An experimental op refuses a bot's entry that declares nothing; the dry run answered
    # each entry as the real run does, the one written alone for its label included.
    outcomes = [(r["outcome"], r["reason"]) for r in out["results"]]
    assert outcomes == [
        ("written", ""),
        ("written", ""),
        ("refused", "derivation_required"),
    ], out
    assert [(r["outcome"], r["reason"]) for r in dry["results"]] == outcomes, dry
    assert out["results"][0]["input_namespaces"] == [R1]
    assert await _heads(w, "loom.memory", "memory_key", import_key(declared)) == [(SHADOW, [R1])]
    # A re-run skips an entry against the version its writer is served. x does not read
    # `r1`, so x is not served the first entry's version and writes it again, under the
    # same label; a token of x's that reads `r1` skips both.
    again = await w.ok(w.x, "memory.import", body)
    assert [r["outcome"] for r in again["results"][:2]] == ["written", "skipped"], again
    assert await _heads(w, "loom.memory", "memory_key", import_key(declared)) == [(SHADOW, [R1])]
    reader = mint_test_token(org=w.org, namespaces=[NS, R1], roles=["writer"], subject=X.subject)
    served_both = await w.ok(reader, "memory.import", body)
    assert [r["outcome"] for r in served_both["results"][:2]] == ["skipped", "skipped"]
