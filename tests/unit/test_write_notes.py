"""`write_notes`: the ontology notes of a memory write's triples, read from the namespace's
snapshot once per call before the write, and answered and counted by reason
(`loom.ontology.notes`) only by a write that stored the facts they are about. A dry run
reads none, and a bulk write takes the notes an extraction gave its entries."""

from __future__ import annotations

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
from tests.unit.ch_fake import RecordingCH

SNAP = SimpleNamespace(
    relation_map=relation_map.build([RelationDef("customer_of", aliases=("client_of",))]),
    types=type_tree.EMPTY,
    cold=False,
    relation_state=lambda _spelling, _stored: None,
)
ALIASED = [("acme", "client_of", "bob")]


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
    notes = await write_notes.for_writes(
        "o",
        "n",
        [
            [("acme", "client_of", "bob"), ("acme", "signs", "x1"), ("acme", "renews", "x2")],
            [],
            [("acme", "signs", "bob")],
        ],
    )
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
    assert await write_notes.for_writes("o", "n", [[], []]) == [[], []]
    assert reads == [] and counted == []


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
    notes = await write_notes.for_writes("o", "n", [entry] * 3)
    assert [[n.suggest for n in entry_notes] for entry_notes in notes] == [["customer_of"]] * 3
    assert compared == ["custmer_of"]


@pytest.mark.parametrize("states_facts", [True, False])
@pytest.mark.asyncio
async def test_a_point_write_answers_its_notes_only_when_it_states_its_facts(
    monkeypatch: pytest.MonkeyPatch,
    reads: list[tuple[str, str]],
    counted: list[tuple[str, int]],
    states_facts: bool,
) -> None:
    """A dry run, a proposal, a 'high' row or a merge into another writer's row states no
    fact (`MemorySetOutput._states_facts`): its answer carries no note, and none counts."""

    async def written(input: MemorySetInput, **_k: Any) -> MemorySetOutput:
        out = MemorySetOutput(version=1, noop=not states_facts)
        out._states_facts = states_facts
        return out

    monkeypatch.setattr(write, "_handle_memory_set", written)
    out = await write.handle_memory_set(
        MemorySetInput(
            org="o", namespace="n", agent="a", memory_key="k", value="v", relations=ALIASED
        )
    )
    assert [n.reason for n in out.ontology_notes] == (["alias"] if states_facts else [])
    assert counted == ([("alias", 1)] if states_facts else [])


@pytest.mark.asyncio
async def test_a_dry_run_reads_no_notes(
    monkeypatch: pytest.MonkeyPatch, reads: list[tuple[str, str]]
) -> None:
    """A dry run stores no fact, so neither `memory.set` nor `memory.bulk_set` reads the
    vocabulary for notes it would not answer."""

    async def checked(input: MemorySetInput, **_k: Any) -> MemorySetOutput:
        return MemorySetOutput(version=0, noop=True, dry_run=True)

    async def batch(input: MemoryBulkSetInput, **_k: Any) -> MemoryBulkSetOutput:
        return MemoryBulkSetOutput(written=[_BulkSetResult(memory_key="k", version=0)])

    monkeypatch.setattr(write, "_handle_memory_set", checked)
    monkeypatch.setattr(bulk_set, "_write_batch", batch)
    point = MemorySetInput(
        org="o",
        namespace="n",
        agent="a",
        memory_key="k",
        value="v",
        relations=ALIASED,
        dry_run=True,
    )
    assert (await write.handle_memory_set(point)).ontology_notes == []
    entry = _BulkSetEntry(memory_key="k", value="v", relations=ALIASED)
    bulk = MemoryBulkSetInput(org="o", namespace="n", agent="a", entries=[entry])
    out = await bulk_set.handle_memory_bulk_set(bulk, dry_run=True)
    assert out.written[0].ontology_notes == []
    assert reads == []


@pytest.mark.asyncio
async def test_a_bulk_write_answers_and_counts_the_notes_an_extraction_gave_its_entries(
    monkeypatch: pytest.MonkeyPatch,
    reads: list[tuple[str, str]],
    counted: list[tuple[str, int]],
) -> None:
    """`memory.set_from_messages` notes each fact with its types (`pipeline._fact_notes`):
    the bulk write answers and counts those, type notes included, and reads none again."""
    alias = Note("relation_verb", "client_of", "alias", "customer_of", "alias text")
    typed = Note("entity_type", "gizmo", "type_unregistered", "", "type text")
    entries = [_BulkSetEntry(memory_key=k, value=k, relations=ALIASED) for k in ("noted", "quiet")]
    entries[0]._notes = (alias, typed)
    entries[1]._notes = ()
    results = [_BulkSetResult(memory_key=e.memory_key, version=1) for e in entries]
    for r in results:
        r._states_facts = True

    async def batch(input: MemoryBulkSetInput, **_k: Any) -> MemoryBulkSetOutput:
        return MemoryBulkSetOutput(written=results)

    monkeypatch.setattr(bulk_set, "_write_batch", batch)
    out = await bulk_set.handle_memory_bulk_set(
        MemoryBulkSetInput(org="o", namespace="n", agent="a", entries=entries)
    )
    assert [[n.name for n in r.ontology_notes] for r in out.written] == [["client_of", "gizmo"], []]
    assert counted == [("alias", 1), ("type_unregistered", 1)]
    assert reads == []


@pytest.mark.asyncio
async def test_a_bulk_entry_answers_its_notes_only_when_it_states_its_facts(
    monkeypatch: pytest.MonkeyPatch,
    reads: list[tuple[str, str]],
    counted: list[tuple[str, int]],
) -> None:
    """Of two entries stating one alias, only the one whose row the graph projections
    write answers and counts its note; the other (refused, unchanged, merged, 'high' or
    a dry run) answers none."""
    stored, skipped = (_BulkSetResult(memory_key=k, version=1) for k in ("stored", "skipped"))
    stored._states_facts = True

    async def batch(input: MemoryBulkSetInput, **_k: Any) -> MemoryBulkSetOutput:
        return MemoryBulkSetOutput(written=[stored, skipped])

    monkeypatch.setattr(bulk_set, "_write_batch", batch)
    out = await bulk_set.handle_memory_bulk_set(
        MemoryBulkSetInput(
            org="o",
            namespace="n",
            agent="a",
            entries=[
                _BulkSetEntry(memory_key=key, value=key, relations=ALIASED)
                for key in ("stored", "skipped")
            ],
        )
    )
    assert [[n.reason for n in r.ontology_notes] for r in out.written] == [["alias"], []]
    assert counted == [("alias", 1)]


@pytest.mark.asyncio
async def test_the_entries_the_graph_projections_write_are_the_ones_that_state_their_facts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_bulk_run_projections` marks the results of the entries it projects: a row the
    batch wrote, not a 'high' one and not an entry that wrote nothing."""

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    for name in (
        "_drop_undeclared_of_rows_made_high",
        "_bulk_settle_then_audit",
        "_bulk_resolve_entities",
        "write_entity_vectors",
        "write_entity_edges",
        "write_entity_triples",
        "write_derived_facts",
    ):
        monkeypatch.setattr(bulk_set, name, nothing)
    secret = "00000000-0000-0000-0000-000000000002"
    keys = ("plain", "secret", "unchanged")
    bulk = MemoryBulkSetInput(
        org="o",
        namespace="n",
        agent="a",
        entries=[_BulkSetEntry(memory_key=k, value="v", relations=ALIASED) for k in keys],
    )
    state = _BulkWriteState()
    state.results = [
        _BulkSetResult(
            memory_key="plain", version=1, memory_id="00000000-0000-0000-0000-000000000001"
        ),
        _BulkSetResult(memory_key="secret", version=1, memory_id=secret),
        _BulkSetResult(memory_key="unchanged", version=0),
    ]
    state.memory_rows = [
        {"memory_id": secret, "memory_key": "secret", "version": 1, "sensitivity": "high"}
    ]
    await bulk_set._bulk_run_projections(RecordingCH(), bulk, state, None, None, {})  # type: ignore[arg-type]
    assert [r._states_facts for r in state.results] == [True, False, False]
