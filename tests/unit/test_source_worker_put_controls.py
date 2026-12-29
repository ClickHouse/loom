"""A source assigned to a worker under its retention and first-run window: the claim
answers the earliest item time a new copy is stored at, a put past retention or before
the window with no copy stored answers `unchanged` and stores nothing, a put with a copy,
at its id or at the listed id it moved from, or with no item time is stored, controls
that cannot be read refuse the put and block the claim, a copy reported gone already past
retention is removed for good unless a legal hold keeps it, and a mirrored source keeps
nothing out by controls it kept from before its switch."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.datetimes import iso_utc_ms
from server.knowledge.app import document_state, legal_holds
from server.knowledge.app import source_worker_turns as turns
from server.knowledge.app.document_removals import RemoveResult
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable
from server.knowledge.domain.source_controls import Controls, ControlsUnreadable
from server.knowledge.store import documents as documents_repo
from tests.unit import test_source_worker_ops as ops
from tests.unit.hold_deferral_fakes import Records
from tests.unit.hold_deferral_fakes import records as records  # the fixture
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_source_worker_mirrored import _list, _mirrored, _Mirrors
from tests.unit.test_source_worker_mirrored import mirror as mirror  # the fixture
from tests.unit.test_source_worker_ops import library as library  # the fixture
from tests.unit.test_source_worker_ops import world as world  # the fixture

ADDED = ops.START - timedelta(days=5)


@pytest.fixture
def controls(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """What `controls_of` answers: Controls, or an exception it raises."""
    held: dict[str, Any] = {"now": None}

    async def controls_of(src: Any) -> Controls:
        found = held["now"] or Controls(src.source_id)
        if isinstance(found, Exception):
            raise found
        return found

    monkeypatch.setattr(turns.source_controls, "controls_of", controls_of)
    turns._turn_controls.clear()
    yield held
    turns._turn_controls.clear()


def _assigned(w: ops._World) -> Any:
    return w.write(dataclasses.replace(w.assign(), created_at=ADDED))


def _at(days_ago: float) -> str:
    return (ops.START - timedelta(days=days_ago)).isoformat()


def _sid(w: ops._World) -> str:
    return w.rows["notes"].source_id


def test_the_claim_answers_the_later_of_retention_and_the_window(
    world: ops._World, controls: dict[str, Any]
) -> None:
    """Fails when the claim answers no floor for a source with retention or a window, one
    that does not count the window back from the source's creation, or one for a source
    with neither."""
    _assigned(world)
    assert ops._claim().source.item_floor == ""
    world.leases.clear()
    controls["now"] = Controls(_sid(world), 30, "all", backfill_days=10)
    turns._turn_controls.clear()
    floor = ops._claim().source.item_floor
    assert floor == iso_utc_ms(ADDED - timedelta(days=10))
    world.leases.clear()
    controls["now"] = Controls(_sid(world), 3, "all", backfill_days=10)
    assert ops._claim().source.item_floor == iso_utc_ms(ops.START - timedelta(days=3))


def test_unreadable_controls_start_no_turn_and_name_the_source_blocked(
    world: ops._World, controls: dict[str, Any]
) -> None:
    """Fails when a turn starts on a source whose retention cannot be read: the worker
    would fetch and send what retention keeps out."""
    _assigned(world)
    controls["now"] = ControlsUnreadable("bad row")
    out = ops._claim()
    assert out.status == "none"
    assert [(a.name, a.status, a.reason) for a in out.attention] == [
        ("notes", "blocked", "retention_unreadable")
    ]


def test_an_acting_change_row_that_does_not_decode_starts_no_turn(
    world: ops._World, controls: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a turn starts on a source whose pending change row does not decode,
    which the served sync gate and the source's listed state block on."""
    _assigned(world)
    sid = _sid(world)

    async def read_changes(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return [{"source_id": sid, "change_id": "pc_1", "state": "pending"}]

    monkeypatch.setattr(turns.source_controls.store, "read_changes", read_changes)
    out = ops._claim()
    assert out.status == "none"
    assert [(a.name, a.status, a.reason) for a in out.attention] == [
        ("notes", "blocked", "retention_unreadable")
    ]


def test_a_put_past_retention_is_unchanged_and_stores_nothing(
    world: ops._World, library: ops._Library, controls: dict[str, Any]
) -> None:
    src = _assigned(world)
    claim = ops._claim().claim
    controls["now"] = Controls(src.source_id, 30, "all")
    out = ops._put(claim, ops._upload(modified_at=_at(40)))
    assert (out.status, out.source_uri) == ("unchanged", assigned_uri(src.source_id, "page-1"))
    assert library.writes == 0 and library.copies(src.source_id) == []
    assert ops._put(claim, ops._upload(modified_at=_at(20))).status == "stored"


def test_a_put_to_a_source_withheld_for_an_acknowledgement_stores_nothing(
    world: ops._World,
    library: ops._Library,
    controls: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a source past the deadline of an acknowledgement it lacks stores an
    upload, which no reader is served until a person acknowledges, or when one whose
    deadline is ahead keeps it out."""
    monkeypatch.setattr(turns.collection_wide_ack, "utc_now", lambda: ops.START)
    src = _assigned(world)
    due = dataclasses.replace(src, upstream_rights={"value": "per_item"}, ack_due_at=_at(-1))
    assert not turns.collection_wide_ack.withheld(world.write(due))
    claim = ops._claim().claim
    assert ops._put(claim, ops._upload("page-2", modified_at=_at(1))).status == "stored"
    held = world.write(dataclasses.replace(due, ack_due_at=_at(1)))
    assert turns.collection_wide_ack.withheld(held)
    world.leases.clear()
    claim = ops._claim().claim
    out = ops._put(claim, ops._upload(modified_at=_at(1)))
    assert (out.status, out.source_uri) == ("unchanged", assigned_uri(src.source_id, "page-1"))
    assert library.copies(src.source_id) == [assigned_uri(src.source_id, "page-2")]


def test_the_window_keeps_out_an_old_item_with_no_copy_and_deletes_nothing(
    world: ops._World, library: ops._Library, controls: dict[str, Any]
) -> None:
    """Fails when an item older than the window with no copy is stored, an item with a
    copy is no longer written when it changes, or one with no item time is kept out."""
    src = _assigned(world)
    claim = ops._claim().claim
    uri = assigned_uri(src.source_id, "page-1")
    assert ops._put(claim, ops._upload(modified_at=_at(100))).status == "stored"
    controls["now"] = Controls(src.source_id, backfill_days=10)
    turns._turn_controls.clear()
    old = ops._upload("page-2", modified_at=_at(100))
    assert ops._put(claim, old).status == "unchanged"
    assert library.copies(src.source_id) == [uri]
    changed = ops._upload(text=ops.TEXT + " Low water follows.", modified_at=_at(99))
    assert ops._put(claim, changed).status == "stored"
    assert ops._put(claim, ops._upload("page-3", modified_at="")).status == "stored"
    assert ops._put(claim, ops._upload("page-4", modified_at=_at(9))).status == "stored"


def test_a_moved_document_is_held_for_the_window_by_its_listed_copy(
    world: ops._World, library: ops._Library, controls: dict[str, Any]
) -> None:
    """Fails when a put before the window at an id with no copy is kept out although it
    names as `moved_from` a listed id the source holds its copy at: that copy would stay
    stale and be fetched again every turn. Fails too when one naming an id with no copy,
    or with a document another writer made, is stored."""
    src = _assigned(world)
    claim = ops._claim().claim
    library.seed(src.source_id, "page-1")
    theirs = documents_repo.build_document_row(
        prior=None,
        org=ops.ORG,
        namespace=ops.HOME,
        source_uri=assigned_uri(src.source_id, "page-9"),
        content="A member's own.",
        actor="human:wes",
        version=1,
    )
    library.docs[theirs["source_uri"]] = dict(theirs)
    controls["now"] = Controls(src.source_id, backfill_days=10)
    for listed in ("page-8", "page-9"):
        moved = ops._upload("page-2", modified_at=_at(100), moved_from=listed)
        assert ops._put(claim, moved).status == "unchanged"
    moved = ops._upload("page-2", modified_at=_at(100), moved_from="page-1")
    assert ops._put(claim, moved).status == "stored"
    assert assigned_uri(src.source_id, "page-2") in library.copies(src.source_id)


def test_a_mirrored_source_keeps_nothing_out_by_controls_from_before_its_switch(
    world: ops._World,
    library: ops._Library,
    mirror: _Mirrors,
    claims: Any,
    controls: dict[str, Any],
) -> None:
    """Fails when the retention or window of the controls row a source kept from before
    its switch to mirrored access names a floor or keeps an upload out: a mirrored source
    takes neither, and no read shows them or call clears them."""
    src = _mirrored(world)
    controls["now"] = Controls(src.source_id, 30, "all", backfill_days=10)
    turn = ops._claim()
    assert turn.source.item_floor == ""
    put = ops._put(turn.claim, ops._upload(modified_at=_at(100), access=_list()))
    assert put.status == "stored"


def test_unreadable_controls_refuse_the_put(
    world: ops._World, library: ops._Library, controls: dict[str, Any]
) -> None:
    src = _assigned(world)
    claim = ops._claim().claim
    controls["now"] = ControlsUnreadable("bad row")
    turns._turn_controls.clear()
    refused = ops._refused(lambda: ops._put(claim), "PRECONDITION_FAILED")
    assert refused.extra["reason"] == "retention_unreadable"
    assert library.writes == 0 and library.copies(src.source_id) == []


def _head(days_old: float | None, *, deleted: bool = False) -> HeadFacts:
    md = {} if days_old is None else {"source_modified_at": _at(days_old)}
    return HeadFacts(1, deleted, None, "-", "d1", 1, md, ())


@pytest.fixture
def removed(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Each `privacy_remove` call, with the heads of five reported copies: one past a
    30-day retention, one inside it, one with no item time, one deleted already, and one
    past it that a legal hold keeps."""
    calls: list[dict[str, Any]] = []
    heads = {
        "old": _head(40),
        "new": _head(5),
        "undated": _head(None),
        "gone": _head(40, deleted=True),
        "kept": _head(40),
    }

    async def head_facts(org: str, namespace: str, uris: Any) -> dict[str, HeadFacts]:
        if "fail" in uris:
            raise RuntimeError("down")
        return {u: heads[u] for u in uris if u in heads}

    async def held_set(org: str, namespace: str) -> HeldSet:
        return HeldSet({}, {"kept": (1,)})

    async def privacy_remove(org: str, namespace: str, uris: Any, **kw: Any) -> RemoveResult:
        calls.append({"namespace": namespace, "uris": list(uris), **kw})
        return RemoveResult(removed=list(uris))

    monkeypatch.setattr(document_state, "head_facts", head_facts)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    monkeypatch.setattr(turns.document_removals, "privacy_remove", privacy_remove)
    return calls


def _retired(src: Any, *uris: str) -> list[str]:
    turn = SimpleNamespace(src=src, home=src.namespace, holder="h1")
    return asyncio.run(turns._retire_past_retention(turn, list(uris)))  # type: ignore[arg-type]


def test_a_copy_reported_gone_past_retention_is_removed_for_good(
    world: ops._World, controls: dict[str, Any], removed: list[dict[str, Any]]
) -> None:
    """Fails when a reported copy already past retention retires as reported, which keeps
    it restorable, or another copy goes through the retention funnel: a held one among
    them would take a retention deferral, which a retention cleared before the hold's
    release cancels, and keep live a copy its upstream reported gone."""
    src = _assigned(world)
    controls["now"] = Controls(src.source_id, 30, "all")
    reported = ["old", "new", "undated", "gone", "kept"]
    assert _retired(src, *reported) == ["new", "undated", "gone", "kept"]
    (call,) = removed
    assert (call["namespace"], call["uris"], call["cause"]) == (ops.HOME, ["old"], "retention")
    assert call["decided"].mechanism == "retention"
    assert _retired(src, "kept", "new") == ["kept", "new"] and len(removed) == 1


def _revoked_reads(
    monkeypatch: pytest.MonkeyPatch,
    library: ops._Library,
    heads: dict[str, HeadFacts],
    *,
    unread: bool = False,
    held: dict[str, tuple[int, ...]] | None = None,
    before_remove: Callable[[], None] = lambda: None,
) -> list[tuple[list[str], str]]:
    """The reads of a revoked commit's retention step and its retirement: the copies'
    `heads`, and the holds, `unread` or keeping the addresses `held`; and the funnel,
    which calls `before_remove`, then removes its copies from `library`. Each removal,
    with its cause."""
    holds = dict(held or {})
    removed: list[tuple[list[str], str]] = []

    async def head_facts(org: str, namespace: str, uris: Any) -> dict[str, HeadFacts]:
        return {u: heads[u] for u in uris if u in heads}

    async def held_set(org: str, namespace: str) -> HeldSet:
        if unread:
            raise HoldsUnreadable("the holds did not answer")
        return HeldSet({}, holds)

    async def held_documents(org: str, namespace: str, uris: Any) -> dict[str, tuple[int, ...]]:
        if unread:
            raise HoldsUnreadable("the holds did not answer")
        return {u: holds[u] for u in uris if u in holds}

    async def privacy_remove(org: str, namespace: str, uris: Any, **kw: Any) -> RemoveResult:
        before_remove()
        removed.append((list(uris), kw["cause"]))
        for uri in uris:
            library.docs.pop(uri)
        return RemoveResult(removed=list(uris))

    monkeypatch.setattr(document_state, "head_facts", head_facts)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    monkeypatch.setattr(legal_holds, "held_documents", held_documents)
    monkeypatch.setattr(turns.document_removals, "privacy_remove", privacy_remove)
    return removed


_GONE = [{"document_id": d, "kind": "gone"} for d in ("old", "new")]


@pytest.mark.parametrize("holds", ["read", "unread"])
def test_a_revoked_commit_removes_a_reported_copy_past_retention_for_good(
    world: ops._World,
    library: ops._Library,
    controls: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    holds: str,
) -> None:
    """Fails when a last commit that reports revoked access retires a copy it reports
    gone, already past retention, restorably under the revocation: the retention funnel
    removes it for good first, as on any other commit, and the revocation retires the
    rest. Fails too when legal holds that cannot be read refuse that commit, or when the
    funnel removes a copy then: the revocation keeps every copy the holds might cover."""
    src = _assigned(world)
    claim = ops._claim().claim
    controls["now"] = Controls(src.source_id, 30, "all")
    old, new = (library.seed(src.source_id, d) for d in ("old", "new"))
    heads = {old: _head(40), new: _head(5)}
    removed = _revoked_reads(monkeypatch, library, heads, unread=holds == "unread")
    answer = ops._done(claim, error="access_revoked", listing="partial", observations=_GONE)
    assert answer.status == "ok" and world.detail()["status"] == "revoked"
    if holds == "read":
        assert removed == [([old], "retention")] and library.deletes == [[new]]
        assert answer.retired == 2 and library.copies(src.source_id) == []
    else:
        assert removed == [] and library.deletes == [] and answer.retired == 0
        assert sorted(library.copies(src.source_id)) == sorted([old, new])


def test_a_revoked_commit_keeps_a_held_copy_past_retention_for_its_entry(
    world: ops._World,
    library: ops._Library,
    records: Records,
    controls: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a revoked last commit removes for good, through the retention funnel, a
    copy it reports gone that is past retention but that a legal hold it read keeps, or
    retires that copy under the revocation: the copy stays with a deferral, the
    revocation's entry keeps it until nothing holds it, and the other copy is retired."""
    src = _assigned(world)
    claim = ops._claim().claim
    controls["now"] = Controls(src.source_id, 30, "all")
    old, new = (library.seed(src.source_id, d) for d in ("old", "new"))
    heads = {old: _head(40), new: _head(5)}
    removed = _revoked_reads(monkeypatch, library, heads, held={old: (7,)})
    answer = ops._done(claim, error="access_revoked", listing="partial", observations=_GONE)
    assert answer.status == "ok" and world.detail()["status"] == "revoked"
    assert removed == [] and library.deletes == [[new]]
    assert library.copies(src.source_id) == [old] and answer.retired == 1
    (deferral,) = records.deferrals
    assert deferral["docs"] == {old: (7,)}
    ((entry, _),) = world.queued
    assert (entry.source_id, entry.reason) == (src.source_id, "revoked")
    assert world.leases == {}


def test_a_revoked_commit_lands_when_its_retention_funnel_fails(
    world: ops._World,
    library: ops._Library,
    controls: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the retention funnel failing on a revoked last commit, which runs once
    the commit is recorded, fails the commit, leaves the revocation unqueued or keeps the
    turn's lease: the revocation's entry and the retirement worker retire the copies
    restorably, as when the controls cannot be read."""
    src = _assigned(world)
    claim = ops._claim().claim
    controls["now"] = Controls(src.source_id, 30, "all")
    old, new = (library.seed(src.source_id, d) for d in ("old", "new"))

    asked: list[str] = []

    def fails() -> None:
        asked.append("funnel")
        raise RuntimeError("the funnel did not answer")

    heads = {old: _head(40), new: _head(5)}
    removed = _revoked_reads(monkeypatch, library, heads, before_remove=fails)
    answer = ops._done(claim, error="access_revoked", listing="partial", observations=_GONE)
    assert (answer.status, answer.retired) == ("ok", 0)
    assert (world.detail()["status"], world.detail()["retired"]) == ("revoked", 2)
    ((entry, _),) = world.queued
    assert (entry.source_id, entry.reason) == (src.source_id, "revoked")
    assert world.purges == [(src.source_id, "access_revoked")]
    assert asked == ["funnel"] and removed == []
    assert sorted(library.copies(src.source_id)) == sorted([old, new]) and world.leases == {}


def test_a_revoked_commits_retention_funnel_runs_under_the_turn_lease_alone(
    world: ops._World,
    library: ops._Library,
    controls: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a revoked last commit's retention funnel runs while the commit holds the
    namespace's sources lease, which every other write of the namespace's sources waits
    for, or after it gave the turn's lease back, which the retirement worker would take
    and retire the same copies beside the request."""
    sources_held = False

    @contextlib.asynccontextmanager
    async def lease(org: str, namespace: str, **_: Any) -> AsyncIterator[None]:
        nonlocal sources_held
        sources_held = True
        try:
            yield
        finally:
            sources_held = False

    monkeypatch.setattr(ops.source_ops, "sources_lease", lease)
    src = _assigned(world)
    claim = ops._claim().claim
    controls["now"] = Controls(src.source_id, 30, "all")
    old, new = (library.seed(src.source_id, d) for d in ("old", "new"))
    turn_lease = ops.domain.turn_lease_name(ops.ORG, ops.HOME, "notes")
    seen: list[tuple[bool, bool, str]] = []

    def leases() -> None:
        seen.append((sources_held, turn_lease in world.leases, world.detail()["status"]))

    heads = {old: _head(40), new: _head(5)}
    removed = _revoked_reads(monkeypatch, library, heads, before_remove=leases)
    answer = ops._done(claim, error="access_revoked", listing="partial", observations=_GONE)
    assert seen == [(False, True, "revoked")] and removed == [([old], "retention")]
    assert answer.retired == 2 and world.leases == {}


def test_every_reported_copy_retires_as_reported_without_retention_or_a_read(
    world: ops._World, controls: dict[str, Any], removed: list[dict[str, Any]]
) -> None:
    """Fails when a copy goes for good while the source has no retention, its heads
    cannot be read, its controls cannot be read, or its copies live in a mirror."""
    src = _assigned(world)
    assert _retired(src, "old", "new") == ["old", "new"]
    controls["now"] = Controls(src.source_id, 30, "all")
    assert _retired(src, "old", "fail") == ["old", "fail"]
    controls["now"] = ControlsUnreadable("bad row")
    assert _retired(src, "old") == ["old"]
    mirrored = dataclasses.replace(src, access="mirrored")
    controls["now"] = Controls(src.source_id, 30, "all")
    assert _retired(mirrored, "old") == ["old"]
    assert removed == []


def test_a_retention_cleared_during_the_turn_retires_a_reported_copy_as_reported(
    world: ops._World, controls: dict[str, Any], removed: list[dict[str, Any]]
) -> None:
    """Fails when a reported copy goes for good by the retention the turn's puts read
    before an admin cleared it: those controls are cached for up to 30 s, and a cleared
    or lengthened retention is in force at once."""
    src = _assigned(world)
    controls["now"] = Controls(src.source_id, 30, "all")
    turn = SimpleNamespace(src=src, home=src.namespace, holder="h1")
    cached = asyncio.run(turns.turn_controls(turn))  # type: ignore[arg-type]
    assert cached.controls.retention_days == 30
    controls["now"] = Controls(src.source_id)
    assert _retired(src, "old") == ["old"] and removed == []
