"""The version a privacy removal record holds once it is marked `removed` by the record
alone (`document_removals.set_state` handed the facts its caller read): the version of
a deleted head that carries the document the record names, and what the record held
for any other head. The release leg's step (`hold_release._remove_for_privacy`) hands
those facts."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import pg
from server.knowledge.app import document_removals as app
from server.knowledge.app import hold_release
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.removals import NIL_DOC_ID, Removal, of_purged_document
from server.knowledge.store import document_removals as store
from tests.unit.test_document_removals import (
    DOC_A,
    DOC_B,
    NS,
    ORG,
    _head,
    _Holds,
    _remove,
    _World,
)
from tests.unit.test_document_removals import world as world  # the fixture
from tests.unit.test_privacy_remove_heads import _head_read
from tests.unit.test_privacy_remove_heads import settled as settled  # the fixture

ONE = "doc://made-up/one"


async def _deferred(world: _World) -> Removal:
    """The record of document A at `ONE`, left `deferred` by the removal under a hold."""
    world.heads = {ONE: _head(DOC_A, version=7)}
    await _remove([ONE], held=_Holds({ONE: (7,)}))
    return _record(world)


async def _removed(world: _World) -> Removal:
    """The record of document A at `ONE`, written `removed` by the removal that read its
    head at version 7."""
    world.heads = {ONE: _head(DOC_A, version=7)}
    await _remove([ONE])
    return _record(world)


def _stored(world: _World) -> dict[str, Any]:
    (row,) = world.records(ONE)
    return row


def _record(world: _World) -> Removal:
    return store.removal(_stored(world))


def _held(row: dict[str, Any]) -> tuple[str, int, str]:
    return row["state"], row["removed_version"], row["doc_id"]


# Fails when the write of a record marked removed drops the versions it is handed or
# keeps the one the record held in place of one it is handed, when a deleted head of
# another document or a live head gives the record a version (the purge deletes only
# what is older than a deleted head no record of its batch names, and a live head is
# tombstoned by a removal that reads it), or when a record handed no version loses the
# one it held.
@pytest.mark.parametrize(
    ("held_before", "head", "version"),
    [
        (0, _head(DOC_A, deleted=True, version=9), 9),
        (0, _head(DOC_B, deleted=True, version=9), 0),
        (0, None, 0),
        (0, _head(DOC_A, version=9), 0),
        (7, None, 7),
        (7, _head(DOC_A, deleted=True, version=9), 9),
    ],
    ids=[
        "a deleted head of its document",
        "a deleted head of another document",
        "no head",
        "a live head of its document",
        "no head, a record that held a version",
        "a deleted head of its document, a record that held a version",
    ],
)
async def test_a_record_marked_removed_holds_the_version_of_a_deleted_head_of_its_document_alone(
    world: _World,
    settled: list[list[Removal]],
    held_before: int,
    head: HeadFacts | None,
    version: int,
) -> None:
    if held_before:
        await _removed(world)
        await app.set_state(ORG, NS, [_record(world)], "deferred", hold_ids=(7,))
    else:
        await _deferred(world)
    assert _held(_stored(world)) == ("deferred", held_before, DOC_A)
    facts = {ONE: head} if head is not None else {}
    written = await app.set_state(ORG, NS, [_record(world)], "removed", pass_id="p2", heads=facts)
    assert [r.source_uri for r in written] == [ONE]
    assert _held(_stored(world)) == ("removed", version, DOC_A)


# Fails when a head with no document id is not read as the head of a record whose row
# had none: the zero id of a ClickHouse head and the empty id of a Postgres head both
# name the document of such a record.
@pytest.mark.parametrize("no_id", [NIL_DOC_ID, ""], ids=["the zero id", "an empty id"])
async def test_a_record_of_a_row_with_no_id_holds_the_version_of_a_deleted_head_with_none(
    world: _World, settled: list[list[Removal]], no_id: str
) -> None:
    world.heads = {ONE: _head(NIL_DOC_ID, version=7)}
    await _remove([ONE], held=_Holds({ONE: (7,)}))
    assert _held(_stored(world)) == ("deferred", 0, NIL_DOC_ID)
    facts = {ONE: _head(no_id, deleted=True, version=9)}
    await app.set_state(ORG, NS, [_record(world)], "removed", pass_id="p2", heads=facts)
    assert _held(_stored(world)) == ("removed", 9, NIL_DOC_ID)


# Fails when the facts count for a state other than `removed`: a record deferred again or
# purged would take the version of a head its removal did not read.
@pytest.mark.parametrize("state", ["deferred", "purged"])
async def test_a_record_deferred_or_purged_keeps_the_version_it_held_whatever_facts_it_is_handed(
    world: _World, settled: list[list[Removal]], state: str
) -> None:
    await _removed(world)
    assert _held(_stored(world)) == ("removed", 7, DOC_A)
    await app.set_state(
        ORG,
        NS,
        [_record(world)],
        state,
        heads={ONE: _head(DOC_A, deleted=True, version=9)},
    )
    assert _held(_stored(world)) == (state, 7, DOC_A)


# Fails when the release marks a record removed by the record alone without handing the
# write the facts it read.
@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_a_release_marks_a_record_removed_over_a_deleted_head_with_that_heads_version(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    settled: list[list[Removal]],
    postgres: bool,
) -> None:
    # The deferring removal asks the head read itself: it runs before the authority is
    # switched and before the head read is stood in for.
    monkeypatch.setattr(pg, "enabled", lambda: False)
    record = await _deferred(world)
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    read = _head_read(monkeypatch, None) if postgres else None
    world.heads = {ONE: _head(DOC_A, deleted=True, version=9)}
    audits = list(world.audits)
    result = hold_release.LegResult()
    await hold_release._remove_for_privacy(ORG, NS, [record], {}, HeldSet({}, {}), "p2", result)
    assert _held(_stored(world)) == ("removed", 9, DOC_A)
    assert (world.tombstoned, world.audits, result.released) == ([], audits, 1)
    if read is not None:
        assert read.reads == [{ONE: 9}]
    await app.set_state(ORG, NS, [_record(world)], "purged", pass_id="p3")
    purged = _stored(world)
    assert _held(purged) == ("purged", 9, DOC_A)
    of_record = [(purged["doc_id"], purged["removed_version"], purged["changed_at"])]
    # A row of another document counts at or below the version the record holds; a row
    # of the document the record names counts at any version.
    assert not of_purged_document(DOC_B, 11, of_record)
    assert of_purged_document(DOC_B, 9, of_record) and of_purged_document(DOC_B, 8, of_record)
    assert of_purged_document(DOC_A, 12, of_record)
