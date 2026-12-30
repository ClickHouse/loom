"""The backstop catches of `privacy_remove` and `tombstone_again`: a hold placed after the
caller read the holds refuses a page's tombstones, which then delete nothing; the page's
held documents are recorded `deferred` with the holds covering them, never `removed`. A
`HeadMoved` the delete sent again raises ends the call before that, its records still
`removed`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import pytest

from server.core.errors import HoldsUnreadableError, LegalHoldError
from server.core.pg_lease import PublicationPending
from server.knowledge.app import document_removals as app
from server.knowledge.app.removal_audit import DEFERRED, REMOVED, address_hmac, address_sha256
from server.knowledge.domain.legal_holds import HoldsUnreadable
from server.knowledge.domain.removals import NoHolds
from server.knowledge.store import document_removals as store
from server.knowledge.store.pg_documents import HeadMoved
from tests.unit.test_document_removals import (
    ACTOR,
    DOC_A,
    DOC_B,
    NS,
    ORG,
    RETENTION,
    _head,
    _World,
)
from tests.unit.test_document_removals import world as world  # the fixture

U1, U2 = "doc://one", "doc://two"


class _Refusing:
    """`knowledge.bulk_delete` raising each of `refusals` in turn, then deleting."""

    def __init__(self, w: _World, refusals: Sequence[Exception]) -> None:
        self.w, self.refusals, self.calls = w, list(refusals), []
        self.handed: list[dict[str, int] | None] = []  # the versions each call was handed

    async def __call__(
        self, input: Any, *, review_route: str, over: Mapping[str, int] | None = None
    ) -> None:
        self.calls.append(list(input.source_uris))
        self.handed.append(None if over is None else dict(over))
        if self.refusals:
            raise self.refusals.pop(0)
        for u in input.source_uris:
            self.w.heads[u] = _head(self.w.heads[u].doc_id, deleted=True)


def _refuse(
    monkeypatch: pytest.MonkeyPatch,
    w: _World,
    refusals: Sequence[Exception],
    held_now: dict[str, tuple[int, ...]] | None,
) -> _Refusing:
    deletes = _Refusing(w, refusals)

    async def held_documents(org: str, ns: str, uris: Sequence[str]) -> Any:
        if held_now is None:
            raise HoldsUnreadable("ReadTimeout")
        return {u: n for u, n in held_now.items() if u in uris}

    monkeypatch.setattr(app.writes, "handle_knowledge_bulk_delete", deletes)
    monkeypatch.setattr(app.legal_holds, "held_documents", held_documents)
    return deletes


async def _remove(uris: Sequence[str]) -> app.RemoveResult:
    return await app.privacy_remove(
        ORG,
        NS,
        uris,
        cause="retention",
        source=None,
        pass_id="p1",
        actor=ACTOR,
        held=NoHolds(),
        decided=RETENTION,
    )


def _state(w: _World, uri: str) -> tuple[str, list[int]]:
    (rec,) = w.records(uri)
    return rec["state"], list(rec["hold_ids"])


def _audited(w: _World, event: str) -> set[str]:
    return {s["address_hmac"] for e, _, subjects in w.audits if e == event for s in subjects}


@pytest.mark.parametrize(
    "refusal",
    [
        LegalHoldError("held", held_count=1),  # the op's up-front check
        LegalHoldError("A namespace admin has preserved this document."),  # the backstop
    ],
)
async def test_a_hold_placed_since_defers_its_documents_and_the_rest_go(
    world: _World, monkeypatch: pytest.MonkeyPatch, refusal: Exception
) -> None:
    world.heads = {U1: _head(DOC_A, version=5), U2: _head(DOC_B, version=6)}
    deletes = _refuse(monkeypatch, world, [refusal], {U1: (7,)})
    result = await _remove([U1, U2])
    assert (result.removed, result.deferred) == ([U2], [U1])
    assert _state(world, U1) == ("deferred", [7]) and _state(world, U2)[0] == "removed"
    # The record left deferred holds no version of the head; the removed one holds its.
    assert [r["removed_version"] for u in (U1, U2) for r in world.records(u)] == [0, 6]
    assert deletes.calls == [[U1, U2], [U2]]
    assert _audited(world, DEFERRED) == {address_hmac(ORG, NS, U1)}
    assert _audited(world, REMOVED) == {address_hmac(ORG, NS, U2)}


# Fails when the delete sent again for the addresses no hold covers is handed no version,
# or another one than the removal's facts read answered.
async def test_the_delete_sent_again_after_a_hold_s_refusal_is_handed_the_same_versions(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.heads = {U1: _head(DOC_A, version=5), U2: _head(DOC_B, version=6)}
    deletes = _refuse(monkeypatch, world, [LegalHoldError("held", held_count=1)], {U1: (7,)})
    result = await _remove([U1, U2])
    assert (result.removed, result.deferred) == ([U2], [U1])
    assert deletes.handed == [{U1: 5, U2: 6}, {U2: 6}]


# Fails when a `HeadMoved` the delete sent again raises does not end the call, or when
# the held address's record or its audit row is written `deferred` before that delete
# answers.
async def test_the_delete_sent_again_refused_for_a_moved_address_ends_the_removal_with_the_held_record_removed(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.heads = {U1: _head(DOC_A, version=5), U2: _head(DOC_B, version=6)}
    refusals = [LegalHoldError("held", held_count=1), HeadMoved(U2)]
    deletes = _refuse(monkeypatch, world, refusals, {U1: (7,)})
    with pytest.raises(HeadMoved) as refused:
        await _remove([U1, U2])
    assert (refused.value.source_uri, refused.value.status_code) == (U2, 409)
    assert deletes.calls == [[U1, U2], [U2]]
    assert _state(world, U1) == ("removed", [])
    assert _audited(world, DEFERRED) == set()


async def test_unread_holds_defer_the_whole_page(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.heads = {U1: _head(DOC_A), U2: _head(DOC_B)}
    _refuse(monkeypatch, world, [HoldsUnreadableError("unread")], None)
    result = await _remove([U1, U2])
    assert (result.removed, sorted(result.deferred)) == ([], [U1, U2])
    assert _state(world, U1) == _state(world, U2) == ("deferred", [])
    assert _audited(world, REMOVED) == set()


async def test_refused_twice_the_rest_is_deferred_with_no_hold(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.heads = {U1: _head(DOC_A), U2: _head(DOC_B)}
    refused = LegalHoldError("held", held_count=1)
    _refuse(monkeypatch, world, [refused, refused], {U1: (7,)})
    result = await _remove([U1, U2])
    assert sorted(result.deferred) == [U1, U2] and result.removed == []
    assert _state(world, U1) == ("deferred", [7]) and _state(world, U2) == ("deferred", [])


async def test_a_pending_publication_is_a_removal(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.heads = {U1: _head(DOC_A)}
    _refuse(monkeypatch, world, [PublicationPending()], {})
    result = await _remove([U1])
    assert result.removed == [U1] and _state(world, U1)[0] == "removed"


@pytest.mark.parametrize(
    ("refusal", "held_now", "expected"),
    [
        (
            LegalHoldError("held", held_count=1),
            {U1: (7,)},
            {U1: ("deferred", [7]), U2: ("deferred", [])},
        ),
        (HoldsUnreadableError("unread"), None, {U1: ("deferred", []), U2: ("deferred", [])}),
    ],
    ids=["held", "unreadable"],
)
async def test_a_refused_repair_defers_its_records(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    refusal: Exception,
    held_now: dict[str, tuple[int, ...]] | None,
    expected: dict[str, tuple[str, list[int]]],
) -> None:
    world.heads = {U1: _head(DOC_A), U2: _head(DOC_B)}
    await _remove([U1, U2])  # removed and tombstoned
    world.heads = {U1: _head(DOC_A), U2: _head(DOC_B)}  # a restore raced the removal
    world.audits.clear()
    _refuse(monkeypatch, world, [refusal], held_now)
    removed = await store.removed_records(ORG, NS, [address_sha256(U1), address_sha256(U2)])
    records = [rs[0] for rs in removed.values()]
    out = await app.tombstone_again(ORG, NS, records, actor="worker:purge", pass_id="p2")
    assert out == [] and world.audits == []
    assert {u: _state(world, u) for u in (U1, U2)} == expected
