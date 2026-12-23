"""Each op that stores content labels what it stores, in this process over HTTP on a server
that requires a token (`test_write_label_rules.served`).

A bot whose run read `r1`, a namespace a reader of the target cannot read, calls each op
of `label_store_cases.STORE_CASES` into the target: the head row is stored in the target's
derived shadow with `r1` in its label, and the answer says so. A bulk write labels each
entry on its own: an entry that declares `labels` is stored under them beside one that
declares nothing, an entry whose label is too wide or cites a run the writer may not cite
is refused alone, and an unreadable run record refuses the whole call before any write.
An import proves its entries' labels with `labels_applied`, on a dry run too. The cases
read the stored rows from ClickHouse, so they skip under the Postgres authority.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from server.memory.app import run_reads
from server.memory.domain.import_keys import import_key
from server.settings import settings
from tests.integration.label_store_cases import AGENT, STORE_CASES, TEXT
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


async def _run_read_r1(w: World, run: str) -> dict[str, str]:
    """Bot x's run `run`, which read `r1`; the header that names it."""
    await run_reads.begin(w.org, run, X)
    await _read(w.org, f"run:{run}", X, R1)
    return {"X-Loom-Run-Id": run}


async def _heads(w: World, table: str, column: str, value: str) -> list[tuple[str, list[str]]]:
    """The namespace and label (without incarnations) of each stored row of `table` whose
    `column` is `value`."""
    rows = await w.store.query_all(
        f"SELECT namespace, input_namespaces FROM {table} FINAL"
        f" WHERE org = {{org:String}} AND {column} = {{v:String}}"
        " SETTINGS select_sequential_consistency = 1",
        {"org": w.org, "v": value},
    )
    return [(str(r["namespace"]), _names(r["input_namespaces"])) for r in rows]


def _names(entries: Sequence[str]) -> list[str]:
    return sorted(str(e).split("#", 1)[0] for e in entries)


@pytest.mark.parametrize("op", sorted(STORE_CASES))
async def test_a_bots_write_after_a_restricted_read_is_stored_labelled(
    world: World,  # noqa: F811
    op: str,
) -> None:
    w, case = world, STORE_CASES[op]
    sent = await _run_read_r1(w, f"store-{op.replace('.', '-')}")
    for before, body in case.before:
        await w.ok(w.x, before, {"namespace": NS, **body}, **sent)
    reply = await w.ok(w.x, op, {"namespace": NS, **case.body}, **sent)
    answer = case.answer(reply)
    assert (answer["label_checked"], answer["input_namespaces"]) == (True, [R1]), reply
    assert await _heads(w, case.table, case.column, case.value) == [(SHADOW, [R1])]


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
    # A stable op stores a bot's undeclared entry unchecked, with the reason.
    assert (plain["written"], plain["label_checked"]) == (True, False), reply
    assert plain["label_unchecked_reason"] == "derivation_required"
    assert await _heads(w, "loom.documents", "source_uri", "notes/declared.md") == [(SHADOW, [R1])]
    assert await _heads(w, "loom.documents", "source_uri", "notes/plain.md") == [(NS, [])]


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
    assert got == [
        ("wide", False, "label_too_wide"),
        ("unknown", False, "derivation_unknown"),
        ("kept", True, ""),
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
    monkeypatch.setattr(run_reads, "reads_of", unreadable)
    entries = [{"memory_key": "first", "value": TEXT}, {"memory_key": "second", "value": TEXT}]
    r = await w.op(
        w.x, "memory.bulk_set", {"namespace": NS, "agent": AGENT, "entries": entries}, **sent
    )
    assert (r.status_code, r.json()["detail"]["reason"]) == (503, "derivation_pending"), r.text
    assert await _heads(w, "loom.memory", "memory_key", "first") == []


async def test_an_import_answers_how_many_entries_labels_it_applied(
    world: World,  # noqa: F811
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
    # An experimental op refuses a bot's entry that declares nothing.
    assert [(r["outcome"], r["reason"]) for r in out["results"]] == [
        ("written", ""),
        ("written", ""),
        ("refused", "derivation_required"),
    ], out
    assert out["results"][0]["input_namespaces"] == [R1]
    assert await _heads(w, "loom.memory", "memory_key", import_key(declared)) == [(SHADOW, [R1])]
    again = await w.ok(w.x, "memory.import", body)
    assert [r["outcome"] for r in again["results"][:2]] == ["skipped", "skipped"], again
