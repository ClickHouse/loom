"""`speaker_documents.erase_derived` removes a judged document only while its head is the
document its own head read found: a revision a writer stores before the removal's read
gets a fresh doc_id, and the call leaves it untouched and answers it as revised. A
document erased whatever its head is (no revision judged) is removed as it is then."""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from server.knowledge.app import document_state, speaker_documents
from server.knowledge.app.document_state import HeadFacts
from tests.unit.test_document_removals import DOC_A, DOC_B, _head, _World
from tests.unit.test_document_removals import world as world  # the fixture
from tests.unit.test_erasure_removal_refused import E1, NO_HOLDS, NS, ONE, ORG, _Reads
from tests.unit.test_erasure_removal_refused import reads as reads  # the fixture


@pytest.fixture
def revised_after_the_first_read(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The head of ONE is DOC_A at revision 3 for the call's first head read, and DOC_B,
    a revision a writer stored, from the next read on."""
    world.heads = {ONE: _head(DOC_A)}
    read = document_state.head_facts

    async def head_facts(org: str, ns: str, uris: Sequence[str]) -> dict[str, HeadFacts]:
        facts = await read(org, ns, uris)
        world.heads[ONE] = _head(DOC_B)._replace(revision=4)
        return facts

    monkeypatch.setattr(document_state, "head_facts", head_facts)


# Fails when the removal records and tombstones whatever head its own read finds.
@pytest.mark.usefixtures("revised_after_the_first_read")
async def test_a_judged_document_revised_before_the_removals_read_is_left_as_revised(
    world: _World, reads: _Reads
) -> None:
    reads.kept = None
    res, revised = await speaker_documents.erase_derived(
        ORG, NS, {ONE: 3}, erasure_id=E1, held=NO_HOLDS
    )
    assert (res.done, res.left, revised) == ([], [], [ONE])
    assert (world.rows, world.tombstoned, world.audits) == ({}, [], [])


@pytest.mark.usefixtures("revised_after_the_first_read")
async def test_a_document_erased_whatever_its_head_is_takes_the_head_the_removal_reads(
    world: _World, reads: _Reads
) -> None:
    reads.kept = None
    _res, revised = await speaker_documents.erase_derived(
        ORG, NS, {ONE: None}, erasure_id=E1, held=NO_HOLDS
    )
    assert revised == []
    [record] = world.records(ONE)
    assert (record["state"], record["doc_id"]) == ("removed", DOC_B)
    assert [uris for uris, _route, _actor in world.tombstoned] == [[ONE]]
