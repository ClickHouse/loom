"""`write_notes`: the ontology notes of a memory write's triples and entity types, read from
the namespace's snapshot once per call before the write, and answered and counted by reason
(`loom.ontology.notes`) only by a write that stored the facts they are about. A dry run
reads none, and a bulk write takes the notes an extraction gave its entries."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.identity.app import namespace_ontology
from server.identity.domain import ontology_notes, relation_map, type_tree
from server.identity.domain.ontology_notes import Note
from server.identity.domain.relations import RelationDef
from server.memory.api.models_bulk import (
    MemoryBulkSetInput,
    MemoryBulkSetOutput,
    _BulkSetEntry,
    _BulkSetResult,
)
from server.memory.api.models_crud import MemorySetInput, MemorySetOutput
from server.memory.app import bulk_set, write, write_notes
from server.memory.app.bulk_rows import _BulkWriteState
from server.memory.app.bulk_verdicts import BulkVerdictPlan
from server.memory.app.set_commit import _SetWrite
from server.memory.app.write_notes import Noted, Stated
from server.memory.domain.labels import Pair
from tests.unit.bulk_stubs import BatchEmbedder, StubCH, no_delete_in_flight, wire_stubs

SNAP = SimpleNamespace(
    relation_map=relation_map.build([RelationDef("customer_of", aliases=("client_of",))]),
    types=type_tree.EMPTY,
    cold=False,
    relation_state=lambda _spelling, _stored: None,
)
ALIASED = [("acme", "client_of", "bob")]
_ACCOUNT = type_tree.TypeEntry("account", "accepted")


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    monkeypatch.setattr(
        write_notes.metrics, "record_ontology_notes", lambda reason, n=1: out.append((reason, n))
    )
    return out


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []

    async def snapshot(org: str, namespace: str) -> Any:
        out.append((org, namespace))
        return SNAP

    monkeypatch.setattr(namespace_ontology, "snapshot_or_none", snapshot)
    return out


@pytest.mark.asyncio
async def test_each_entry_is_noted_and_counted_only_once_stored(
    reads: list[tuple[str, str]], counted: list[tuple[str, int]]
) -> None:
    noted = await write_notes.for_writes(
        "o",
        "n",
        [
            Stated(
                [("acme", "client_of", "bob"), ("acme", "signs", "x1"), ("acme", "renews", "x2")]
            ),
            Stated([]),
            Stated([("acme", "signs", "bob")]),
        ],
    )
    notes = [n.notes for n in noted]
    reasons = [[n.reason for n in entry] for entry in notes]
    assert reasons == [["alias", "unregistered", "unregistered"], [], ["unregistered"]]
    assert reads == [("o", "n")]
    # Read before the write, so a write that fails or stores nothing counts none.
    assert counted == []
    answered = write_notes.answered(notes[0])
    assert [(n.name, n.reason, n.stored_as) for n in answered] == [
        ("client_of", "alias", "customer_of"),
        ("signs", "unregistered", ""),
        ("renews", "unregistered", ""),
    ]
    assert counted == [("alias", 1), ("unregistered", 2)]


@pytest.mark.asyncio
async def test_a_write_stating_no_triple_reads_and_counts_nothing(
    reads: list[tuple[str, str]], counted: list[tuple[str, int]]
) -> None:
    assert await write_notes.for_writes("o", "n", [Stated([]), Stated([])]) == [
        Noted([], None),
        Noted([], None),
    ]
    assert reads == [] and counted == []


@pytest.mark.parametrize(
    ("given", "stored"),
    [
        (None, None),
        ({}, {}),
        ({"Acme Corp": "Account", "bob": "person", "nobody": "account"}, {"acme corp": "account"}),
    ],
)
@pytest.mark.asyncio
async def test_a_write_stores_the_types_of_its_entity_types_that_resolve(
    monkeypatch: pytest.MonkeyPatch,
    reads: list[tuple[str, str]],
    given: dict[str, str] | None,
    stored: dict[str, str] | None,
) -> None:
    """A sent map, `{}` included, reads the snapshot and stores exactly the pairs that name
    an entity of the write and resolve to an accepted type; None stores none."""
    typed = SimpleNamespace(**{**vars(SNAP), "types": type_tree.build([_ACCOUNT])})

    async def snapshot(org: str, namespace: str) -> Any:
        reads.append((org, namespace))
        return typed

    monkeypatch.setattr(namespace_ontology, "snapshot_or_none", snapshot)
    ((notes, types),) = await write_notes.for_writes(
        "o", "n", [Stated([], given, ["Acme Corp", "bob"])]
    )
    assert types == stored
    assert reads == ([("o", "n")] if given is not None else [])
    assert sorted((n.name, n.reason) for n in notes) == sorted(
        [("person", "type_unregistered"), ("nobody", "entity_not_named")] if given else []
    )


@pytest.mark.parametrize("snap", [None, SNAP])
@pytest.mark.asyncio
async def test_no_type_is_stored_or_cleared_without_an_accepted_type_read(
    monkeypatch: pytest.MonkeyPatch, snap: Any
) -> None:
    """An unread snapshot, or one that accepts no type, stores no type row: a sent map
    clears nothing it could not check."""

    async def snapshot(org: str, namespace: str) -> Any:
        return snap

    monkeypatch.setattr(namespace_ontology, "snapshot_or_none", snapshot)
    ((_, types),) = await write_notes.for_writes("o", "n", [Stated([], {}, ["acme"])])
    assert types is None


@pytest.mark.asyncio
async def test_the_writes_of_one_call_compare_a_spelling_with_the_vocabulary_once(
    monkeypatch: pytest.MonkeyPatch, reads: list[tuple[str, str]]
) -> None:
    compared: list[str] = []
    closest = ontology_notes._closest

    def counted_closest(snap: Any, kind: Any, key: str) -> str:
        compared.append(key)
        return closest(snap, kind, key)

    monkeypatch.setattr(ontology_notes, "_closest", counted_closest)
    entry = [("acme", "custmer_of", "bob")]
    noted = await write_notes.for_writes("o", "n", [Stated(entry)] * 3)
    assert [[n.suggest for n in entry_notes] for entry_notes, _ in noted] == [["customer_of"]] * 3
    assert compared == ["custmer_of"]


ALIAS = Note("relation_verb", "client_of", "alias", "customer_of", "alias text")


def _set_pass(monkeypatch: pytest.MonkeyPatch, row: dict[str, Any], noted: Noted) -> None:
    """A memory.set pass over a key with no row whose phases before its answer are
    stand-ins: it builds `row`, reads `noted` and answers a stored version."""

    async def resolved(input: MemorySetInput) -> tuple[MemorySetInput, str, str]:
        return input, input.memory_type, ""

    async def fetched(input: MemorySetInput, ch: Any) -> tuple[Any, ...]:
        return None, None, None, Pair(served=None, hidden=(), live=()), None, None

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    async def unguarded(*_a: Any, **_k: Any) -> tuple[bool, None]:
        return False, None

    async def unstated(*_a: Any, **_k: Any) -> str:
        return ""

    async def decided(w: _SetWrite, *_a: Any, **_k: Any) -> MemorySetOutput:
        w.memory_row, w.noted = row, noted
        return MemorySetOutput(version=1, memory_id="m1")

    monkeypatch.setattr(write, "get_client", lambda: None)
    monkeypatch.setattr(write.pg, "enabled", lambda: False)
    monkeypatch.setattr(write, "_set_resolve_type", resolved)
    monkeypatch.setattr(write, "_set_fetch_existing", fetched)
    monkeypatch.setattr(write.org_quota, "refuse", nothing)
    monkeypatch.setattr(write, "_guard_existing_row", unguarded)
    monkeypatch.setattr(write, "_set_expiry", nothing)
    monkeypatch.setattr(write, "_evidence_class", unstated)
    monkeypatch.setattr(write, "_review_outcome", unstated)
    monkeypatch.setattr(write, "_set_decided", decided)


@pytest.mark.parametrize(
    ("status", "stored_in", "states_facts"),
    [("active", "n", True), ("proposed", "n", False), ("active", "n~derived", False)],
)
@pytest.mark.asyncio
async def test_a_point_write_answers_its_notes_and_counts_its_types_once_it_states_its_facts(
    monkeypatch: pytest.MonkeyPatch,
    counted: list[tuple[str, int]],
    status: str,
    stored_in: str,
    states_facts: bool,
) -> None:
    """A proposal, or a labelled write stored in its target's derived shadow, states no
    fact in the target: its answer carries no note, none counts, and it stored no type, so
    an entry of a bulk write it stands for adds none to `types_resolved`."""
    row = {
        "namespace": stored_in,
        "status": status,
        "tombstoned_at": None,
        "sensitivity": "",
        "expires_at": None,
        "pinned_by": "",
    }
    _set_pass(monkeypatch, row, Noted([ALIAS], {"acme": "account"}))
    body = MemorySetInput(
        org="o", namespace="n", agent="a", memory_key="k", value="v", relations=ALIASED
    )
    out = await write._memory_set_once(body)
    assert out._states_facts is states_facts
    assert [n.reason for n in out.ontology_notes] == (["alias"] if states_facts else [])
    assert counted == ([("alias", 1)] if states_facts else [])
    assert out._types_resolved == (1 if states_facts else 0)


@pytest.mark.parametrize(
    ("row_names", "stored", "reasons"),
    [
        # A restatement that sends no entities keeps those of the head it restates.
        (["acme", "_none_"], {"acme": "account"}, []),
        # A new value that sends none names none yet.
        ([], {}, ["entity_not_named"]),
    ],
)
@pytest.mark.asyncio
async def test_a_point_writes_types_are_judged_against_the_entities_its_row_names(
    monkeypatch: pytest.MonkeyPatch,
    row_names: list[str],
    stored: dict[str, str],
    reasons: list[str],
) -> None:
    typed = SimpleNamespace(**{**vars(SNAP), "types": type_tree.build([_ACCOUNT])})

    async def snapshot(org: str, namespace: str) -> Any:
        return typed

    monkeypatch.setattr(namespace_ontology, "snapshot_or_none", snapshot)
    body = MemorySetInput(
        org="o",
        namespace="n",
        agent="a",
        memory_key="k",
        value="Acme renewed.",
        entity_types={"Acme": "Account"},
    )
    w = _SetWrite(
        input=body,
        version=1,
        retyped_from="",
        existing=None,
        expires_at=None,
        memory_row={"entities": row_names},
    )
    notes, types = await write._set_read_notes(w)
    assert types == stored
    assert [n.reason for n in notes] == reasons


def test_a_revision_names_the_entities_its_row_keeps() -> None:
    """An update that sends no entities is typed over those its row keeps: all of them over
    an unchanged value, sent again or not, a declared one the text does not name included;
    those the new value still names over another."""
    from server.core.hashing import sha256_value
    from server.memory.api.models_crud import MemoryUpdateByIdInput
    from server.memory.app import update
    from server.memory.store.rows import MemoryRow

    existing = MemoryRow(
        memory_id="00000000-0000-0000-0000-000000000001",
        org="o",
        namespace="n",
        agent="a",
        user_id="-",
        session_id="-",
        memory_key="k",
        memory_type="semantic",
        value="Acme hired Bob.",
        content_sha256=sha256_value("Acme hired Bob."),
        confidence=1.0,
        version=1,
        pinned=False,
        created_at=datetime(2026, 1, 1),
        expires_at=None,
        entities=["acme", "bob", "payroll", "_none_"],
    )

    def named(**kw: Any) -> list[str]:
        body = MemoryUpdateByIdInput(org="o", memory_id=existing.memory_id, **kw)
        return list(update._stated(body, existing).entities)

    assert named(entity_types={}) == ["acme", "bob", "payroll"]
    assert named(value="Acme hired Bob.", entity_types={}) == ["acme", "bob", "payroll"]
    assert named(value="Acme grew.") == ["acme"]
    assert named(value="Acme grew.", entities=["Carol"]) == ["carol"]


@pytest.mark.asyncio
async def test_a_dry_run_reads_no_notes(
    monkeypatch: pytest.MonkeyPatch, reads: list[tuple[str, str]]
) -> None:
    """A dry run stores no fact, so neither `memory.set` nor `memory.bulk_set` reads the
    vocabulary for notes it would not answer, and the batch resolves no type: its
    `types_resolved` is 0, still present as the proof the SDKs read."""
    point = MemorySetInput(
        org="o",
        namespace="n",
        agent="a",
        memory_key="k",
        value="v",
        relations=ALIASED,
        entity_types={"acme": "account"},
        dry_run=True,
    )
    w = _SetWrite(input=point, version=1, retyped_from="", existing=None, expires_at=None)
    assert await write._set_read_notes(w) == Noted([], None)
    ch, embedder = StubCH(), BatchEmbedder()
    no_delete_in_flight(monkeypatch)
    wire_stubs(monkeypatch, ch, embedder, [])
    entry = _BulkSetEntry(
        memory_key="k", value="v", relations=ALIASED, entity_types={"acme": "account"}
    )
    bulk = MemoryBulkSetInput(
        org="test",
        namespace="personal",
        agent="cursor",
        user_id="u",
        session_id="s",
        entries=[entry],
    )
    out = await bulk_set.handle_memory_bulk_set(bulk, dry_run=True)
    assert out.written[0].ontology_notes == [] and out.types_resolved == 0
    assert reads == [] and ch.insert_calls == []


@pytest.mark.asyncio
async def test_a_bulk_write_answers_the_notes_and_types_of_the_rows_it_stored(
    monkeypatch: pytest.MonkeyPatch, reads: list[tuple[str, str]]
) -> None:
    """Once the batch's rows are in, the pass marks the entries that state their facts
    before the projections run: the answer carries their notes and resolved pairs, and the
    types leg inserts the same rows."""
    typed = SimpleNamespace(**{**vars(SNAP), "types": type_tree.build([_ACCOUNT])})

    async def snapshot(org: str, namespace: str) -> Any:
        reads.append((org, namespace))
        return typed

    inserted: list[str] = []

    async def write_types(input: Any, rows: Any, *_a: Any, **_k: Any) -> None:
        inserted.extend(entry.memory_key for entry, _id, _sha in rows)

    monkeypatch.setattr(namespace_ontology, "snapshot_or_none", snapshot)
    monkeypatch.setattr(bulk_set, "write_entity_types", write_types)
    ch, embedder = StubCH(), BatchEmbedder()
    no_delete_in_flight(monkeypatch)
    wire_stubs(monkeypatch, ch, embedder, [])
    entry = _BulkSetEntry(
        memory_key="k",
        value="Acme signed with Bob.",
        entities=["acme", "bob"],
        relations=ALIASED,
        entity_types={"acme": "account"},
    )
    bulk = MemoryBulkSetInput(
        org="test", namespace="personal", agent="cursor", user_id="u", entries=[entry]
    )
    out = await bulk_set.handle_memory_bulk_set(bulk)
    assert [n.reason for n in out.written[0].ontology_notes] == ["alias"]
    assert out.types_resolved == 1
    assert inserted == ["k"]


def _answered(input: MemoryBulkSetInput, state: _BulkWriteState) -> MemoryBulkSetOutput:
    """The batch's answer from `state`, as its pass ends (`bulk_set._bulk_output`)."""
    return bulk_set._bulk_output(input, state, BulkVerdictPlan(), {})


@pytest.mark.asyncio
async def test_a_bulk_write_answers_and_counts_the_notes_an_extraction_gave_its_entries(
    reads: list[tuple[str, str]],
    counted: list[tuple[str, int]],
) -> None:
    """`memory.set_from_messages` notes each fact with its types (`pipeline._fact_notes`):
    the bulk write answers and counts those, type notes included, and reads none again."""
    typed = Note("entity_type", "gizmo", "type_unregistered", "", "type text")
    entries = [_BulkSetEntry(memory_key=k, value=k, relations=ALIASED) for k in ("noted", "quiet")]
    entries[0]._notes = (ALIAS, typed)
    entries[1]._notes = ()
    bulk = MemoryBulkSetInput(org="o", namespace="n", agent="a", entries=entries)
    state = _BulkWriteState()
    state.results = [_BulkSetResult(memory_key=e.memory_key, version=1) for e in entries]
    for r in state.results:
        r._states_facts = True
    state.notes = await bulk_set._entry_notes(bulk, state)
    out = _answered(bulk, state)
    assert [[n.name for n in r.ontology_notes] for r in out.written] == [["client_of", "gizmo"], []]
    assert counted == [("alias", 1), ("type_unregistered", 1)]
    assert reads == []


@pytest.mark.asyncio
async def test_a_bulk_entry_answers_its_notes_only_when_it_states_its_facts(
    reads: list[tuple[str, str]],
    counted: list[tuple[str, int]],
) -> None:
    """Of two entries stating one alias, only the one whose row the graph projections
    write answers and counts its note; the other (refused, unchanged, merged, 'high' or
    a dry run) answers none."""
    keys = ("stored", "skipped")
    bulk = MemoryBulkSetInput(
        org="o",
        namespace="n",
        agent="a",
        entries=[_BulkSetEntry(memory_key=k, value=k, relations=ALIASED) for k in keys],
    )
    state = _BulkWriteState()
    state.results = [_BulkSetResult(memory_key=k, version=1) for k in keys]
    state.results[0]._states_facts = True
    state.notes = await bulk_set._entry_notes(bulk, state)
    assert counted == []  # read before the write, so a write that fails counts none
    out = _answered(bulk, state)
    assert [[n.reason for n in r.ontology_notes] for r in out.written] == [["alias"], []]
    assert counted == [("alias", 1)]
    assert reads == [("o", "n")]


def test_an_unchanged_entry_that_types_its_stored_row_answers_only_its_type_notes(
    counted: list[tuple[str, int]],
) -> None:
    """An unchanged entry that sent `entity_types` types the stored row it restates
    (`_mark_stated_facts`) but writes no triple (`_projected`): its alias note would say a fact
    was stored under the verb, so it answers and counts only its type note. A written
    entry with the same notes answers both."""
    typed = Note("entity_type", "gizmo", "type_unregistered", "", "type text")
    keys = ("written", "unchanged")
    bulk = MemoryBulkSetInput(
        org="o",
        namespace="n",
        agent="a",
        entries=[
            _BulkSetEntry(memory_key=k, value=k, relations=ALIASED, entity_types={"acme": "gizmo"})
            for k in keys
        ],
    )
    state = _BulkWriteState()
    state.results = [
        _BulkSetResult(memory_key=k, version=v) for k, v in zip(keys, (1, 0), strict=True)
    ]
    for r in state.results:
        r._states_facts = True
    state.notes = [[ALIAS, typed], [ALIAS, typed]]
    out = _answered(bulk, state)
    assert [[n.reason for n in r.ontology_notes] for r in out.written] == [
        ["alias", "type_unregistered"],
        ["type_unregistered"],
    ]
    assert counted == [("alias", 1), ("type_unregistered", 1), ("type_unregistered", 1)]


def test_the_entries_the_graph_projections_write_are_the_ones_that_state_their_facts() -> None:
    """`_mark_stated_facts` marks the results of the entries whose triples the batch writes
    (`_projected`): a row the batch wrote, a proposal and one a later entry retired
    included, not a 'high' one and not an entry that wrote nothing."""
    written = {
        "plain": {"status": "active"},
        "secret": {"status": "active", "sensitivity": "high"},
        "held": {"status": "proposed"},
        "retired": {"status": "superseded"},
    }
    keys = (*written, "unchanged")
    bulk = MemoryBulkSetInput(
        org="o",
        namespace="n",
        agent="a",
        entries=[_BulkSetEntry(memory_key=k, value="v", relations=ALIASED) for k in keys],
    )
    ids = {k: f"00000000-0000-0000-0000-00000000000{n}" for n, k in enumerate(written, 1)}
    state = _BulkWriteState()
    state.results = [
        *(_BulkSetResult(memory_key=k, version=1, memory_id=ids[k]) for k in written),
        _BulkSetResult(memory_key="unchanged", version=0),
    ]
    state.memory_rows = [
        {"memory_id": ids[k], "memory_key": k, "version": 1, **cols} for k, cols in written.items()
    ]
    bulk_set._mark_stated_facts(bulk, state)
    assert [r._states_facts for r in state.results] == [True, False, True, True, False]
