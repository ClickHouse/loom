"""A privacy removal hands its delete the version it read of each address
(`document_removals.privacy_remove`, `tombstone_again`), and a list delete handed versions
(`over` of `writes.handle_knowledge_bulk_delete`) refuses a source it reads at another
version under the sources' claims (`HeadMoved`, 409) before it records, retires or deletes
anything: an address written after the removal read it stays as its writer left it."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import pg
from server.knowledge.api.models_knowledge import KnowledgeBulkDeleteInput
from server.knowledge.app import document_removals as app
from server.knowledge.app import writes as kh
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.domain.removals import NoHolds, Removal
from server.knowledge.store import document_removals as store
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.pg_documents import HeadMoved
from tests.unit.test_document_removals import (
    ACTOR,
    DOC_B,
    NS,
    ORG,
    RETENTION,
    RULE,
    _head,
    _remove,
    _World,
)
from tests.unit.test_document_removals import world as world  # the fixture
from tests.unit.test_knowledge_delete_looks_again import OTHER, URI, _bulk_add, _Deletes, _upsert
from tests.unit.test_privacy_remove_heads import (
    CALLS,
    ONE,
    SUMMARY,
    TRANSCRIPT,
    TWO,
    _head_read,
    _nothing_written,
)
from tests.unit.test_privacy_remove_heads import settled as settled  # the fixture

FIRST, SECOND = "first text", "second text, written after the removal read"
AUTHORITIES = pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
# The real list delete: the `world` fixture puts a stand-in in its place.
_LIST_DELETE = kh.handle_knowledge_bulk_delete


# Fails when the removal's delete is handed no version, the version of a head it does
# not tombstone, or another version than the one its record holds.
async def test_a_removal_hands_its_delete_the_version_it_read_of_each_live_address(
    world: _World,
) -> None:
    gone = "doc://made-up/gone"
    world.heads = {
        ONE: _head(version=7),
        TWO: _head(DOC_B, version=9),
        gone: _head(DOC_B, deleted=True, version=5),
    }
    result = await _remove([ONE, TWO, gone])
    assert result.removed == [ONE, TWO, gone]
    assert world.handed == [{ONE: 7, TWO: 9}]
    (handed,) = world.handed
    assert handed == {u: world.records(u)[0]["removed_version"] for u in (ONE, TWO)}


# Fails when a page's delete is handed the versions of another page's addresses, or of
# the whole call.
async def test_each_page_of_a_removal_is_handed_the_versions_of_its_own_addresses(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app, "TOMBSTONE_PAGE", 2)
    uris = [f"doc://made-up/{i}" for i in range(5)]
    world.heads = {u: _head(version=10 + i) for i, u in enumerate(uris)}
    await _remove(uris)
    assert world.handed == [
        {uris[0]: 10, uris[1]: 11},
        {uris[2]: 12, uris[3]: 13},
        {uris[4]: 14},
    ]


# Fails when a removal whose delete refuses a page for a moved address sends the pages
# after it, takes its records back, or writes an audit row.
async def test_a_page_refused_for_a_moved_address_ends_the_removal_with_its_records_removed(
    world: _World, monkeypatch: pytest.MonkeyPatch, settled: list[list[Removal]]
) -> None:
    monkeypatch.setattr(app, "TOMBSTONE_PAGE", 2)
    uris = [f"doc://made-up/{i}" for i in range(5)]
    world.heads = {u: _head(version=10 + i) for i, u in enumerate(uris)}
    pages: list[list[str]] = []

    async def bulk_delete(input: Any, **_: Any) -> None:
        pages.append(list(input.source_uris))
        if len(pages) == 2:
            raise HeadMoved(uris[2])

    monkeypatch.setattr(app.writes, "handle_knowledge_bulk_delete", bulk_delete)
    with pytest.raises(HeadMoved) as refused:
        await _remove(uris)
    assert (refused.value.source_uri, refused.value.status_code) == (uris[2], 409)
    assert pages == [uris[:2], uris[2:4]]
    assert [r["state"] for u in uris for r in world.records(u)] == ["removed"] * 5
    assert (world.audits, settled) == ([], [])


def _live_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    """`sources.copies_at` answers a live copy at each address it is asked for."""

    async def copies_at(org: str, ns: str, tag: str, uris: list[str], **_: Any) -> dict[str, bool]:
        assert (org, ns, tag) == (ORG, NS, "source:calls")
        return dict.fromkeys(uris, True)

    monkeypatch.setattr(app.source_store, "copies_at", copies_at)


async def _remove_transcript() -> app.RemoveResult:
    return await _remove([TRANSCRIPT], source=CALLS, cause="rule", decided=RULE)


# Fails when the live summary a transcript's removal takes with it is deleted with no
# version handed, or with another one than the facts read answered at its address.
async def test_a_recording_transcript_s_removal_hands_its_delete_the_version_of_its_live_summary(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _live_summary(monkeypatch)
    world.heads = {TRANSCRIPT: _head(version=5), SUMMARY: _head(DOC_B, version=8)}
    result = await _remove_transcript()
    assert result.removed == [TRANSCRIPT, SUMMARY]
    assert world.handed == [{TRANSCRIPT: 5, SUMMARY: 8}]


# Fails when the removal records or deletes while the address of the live summary it
# takes has a head above the row its facts read answered.
async def test_a_recording_transcript_s_removal_is_refused_before_any_record_over_a_head_above_its_live_summary_s_row(
    world: _World, monkeypatch: pytest.MonkeyPatch, settled: list[list[Removal]]
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    _live_summary(monkeypatch)
    read = _head_read(monkeypatch, SUMMARY)
    world.heads = {TRANSCRIPT: _head(version=5), SUMMARY: _head(DOC_B, version=8)}
    with pytest.raises(HeadMoved) as refused:
        await _remove_transcript()
    assert (refused.value.source_uri, refused.value.status_code) == (SUMMARY, 409)
    assert _nothing_written(world, settled) and world.handed == []
    assert read.reads == [{TRANSCRIPT: 5, SUMMARY: 8}]


# Fails when the repair's delete is handed no version, or the version its record holds
# in place of the one the repair read.
async def test_the_repair_of_a_purge_hands_its_delete_the_version_it_read(world: _World) -> None:
    world.heads = {ONE: _head(version=3)}
    await _remove([ONE])
    world.heads = {ONE: _head(version=11)}  # live again under its record
    records = [store.removal(r) for r in world.records(ONE)]
    out = await app.tombstone_again(ORG, NS, records, actor=ACTOR, pass_id="p2")
    assert out == [ONE]
    assert world.handed[-1] == {ONE: 11}


def _list_delete(over: dict[str, int] | None, uris: tuple[str, ...] = (URI, OTHER)) -> Any:
    """`knowledge.bulk_delete`'s handler over `uris`, handed `over` when it is given."""
    body = KnowledgeBulkDeleteInput(org="o", namespace="n", source_uris=list(uris))
    return kh.handle_knowledge_bulk_delete(body, **({} if over is None else {"over": over}))


def _versions(docs: _Deletes) -> dict[str, int]:
    return {u: d.version for u, d in docs.documents.items()}


async def _written_again(docs: _Deletes) -> None:
    await _upsert(SECOND)


async def _deleted(docs: _Deletes) -> None:
    docs.delete(URI, past=docs.documents[URI].version)


async def _row_gone(docs: _Deletes) -> None:
    del docs.documents[URI]


def _entered(monkeypatch: pytest.MonkeyPatch, *seams: tuple[Any, str]) -> list[str]:
    """The names of `seams` (a module and a function of it) in the order they are called
    from here on; each call goes on to the function."""
    entered: list[str] = []

    def recorded(inner: Any, name: str) -> Any:
        def call(*a: Any, **kw: Any) -> Any:
            entered.append(name)
            return inner(*a, **kw)

        return call

    for module, name in seams:
        monkeypatch.setattr(module, name, recorded(getattr(module, name), name))
    return entered


# Fails when a list delete handed versions tombstones a source it reads at another
# version under its claim, or refuses only once it has read the heads, judged the call
# (`judge_all`), entered its governance removal, retired chunks or written a row.
@pytest.mark.overtaken_check
@AUTHORITIES
@pytest.mark.parametrize("change", [_written_again, _deleted, _row_gone])
async def test_a_list_delete_handed_versions_refuses_a_source_at_another_version(
    monkeypatch: pytest.MonkeyPatch, postgres: bool, change: Any
) -> None:
    docs = _Deletes(monkeypatch, postgres=postgres)
    await _bulk_add(FIRST)
    over = _versions(docs)
    await change(docs)
    after = docs.documents.get(URI)
    inserts, retired, log = docs.document_inserts, set(docs.retired), list(docs.log)
    entered = _entered(
        monkeypatch,
        (documents_repo, "document_heads"),
        (kh.document_rules, "judge_all"),
        (kh, "_removal"),
    )
    with pytest.raises(HeadMoved) as refused:
        await _list_delete(over)
    assert (refused.value.source_uri, refused.value.status_code) == (URI, 409)
    assert "reason" not in refused.value.to_detail()
    # The delete's one read under its claim, and nothing after it.
    assert docs.log == [*log, "rows read"]
    # Refused before the head read, the judgement and the governance removal.
    assert entered == []
    assert (docs.document_inserts, docs.retired) == (inserts, retired)
    assert docs.documents.get(URI) == after
    assert docs.documents[OTHER].superseded_at is None and docs.live_text(OTHER) == {FIRST}


async def _run(monkeypatch: pytest.MonkeyPatch, postgres: bool, handed: bool) -> Any:
    """Two sources written and deleted on a store of its own: the delete's count for
    each, and each row's version, whether it is deleted and its live chunk versions."""
    docs = _Deletes(monkeypatch, postgres=postgres)
    await _bulk_add(FIRST)
    out = await _list_delete(_versions(docs) if handed else None)
    return {d.source_uri: d.chunks_tombstoned for d in out.deleted}, {
        u: (d.version, d.superseded_at is not None, docs.live(u)) for u, d in docs.documents.items()
    }


# Fails when the versions handed change what a delete does at sources nobody wrote since
# they were read.
@pytest.mark.overtaken_check
@AUTHORITIES
async def test_a_list_delete_handed_the_versions_it_reads_deletes_as_one_handed_none(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    # A store's constructor points the store functions at itself: one run, then the other.
    counts, rows = await _run(monkeypatch, postgres, handed=True)
    assert (counts, rows) == await _run(monkeypatch, postgres, handed=False)
    assert counts == {URI: 1, OTHER: 1}
    assert {u: (deleted, live) for u, (_, deleted, live) in rows.items()} == {
        URI: (True, set()),
        OTHER: (True, set()),
    }


# Fails when a source the delete was handed no version of is deleted on the delete's own
# read (the comparison that cannot be made refuses), or when the refusal names the first
# or the last such source of the call in place of the least.
@pytest.mark.overtaken_check
@AUTHORITIES
async def test_a_list_delete_refuses_a_source_it_was_handed_no_version_of(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    docs = _Deletes(monkeypatch, postgres=postgres)
    await _bulk_add(FIRST)
    inserts = docs.document_inserts
    for uris in ((URI, OTHER), (OTHER, URI)):
        with pytest.raises(HeadMoved) as refused:
            await _list_delete({}, uris)
        assert refused.value.source_uri == min(URI, OTHER)
    with pytest.raises(HeadMoved) as refused:
        await _list_delete({URI: docs.documents[URI].version})
    assert refused.value.source_uri == OTHER
    assert docs.document_inserts == inserts
    assert all(d.superseded_at is None for d in docs.documents.values())
    # A source with no row and no version handed is at the version its caller read: 0.
    never = "doc-never"
    out = await _list_delete(_versions(docs), (URI, OTHER, never))
    assert {d.source_uri: d.chunks_tombstoned for d in out.deleted} == {URI: 1, OTHER: 1, never: 0}
    assert all(d.superseded_at is not None for d in docs.documents.values())


# Fails when the versions handed stand in for the head read: a head above the row the
# delete read refuses it, handed versions or none.
@pytest.mark.overtaken_check
async def test_a_list_delete_handed_the_versions_it_reads_is_still_refused_by_the_head_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    docs = _Deletes(monkeypatch, postgres=True)
    await _bulk_add(FIRST)
    heads = docs.document_heads

    async def a_head_above(*a: Any, **kw: Any) -> dict[str, documents_repo.DocumentHead]:
        found = await heads(*a, **kw)
        return {u: h._replace(version=h.version + (u == URI)) for u, h in found.items()}

    monkeypatch.setattr(documents_repo, "document_heads", a_head_above)
    inserts = docs.document_inserts
    refusals = []
    for over in (_versions(docs), None):
        with pytest.raises(HeadMoved) as refused:
            await _list_delete(over)
        refusals.append((type(refused.value), refused.value.source_uri))
    assert refusals[0] == refusals[1] and refusals[0][1] == URI
    assert docs.document_inserts == inserts
    assert all(d.superseded_at is None for d in docs.documents.values())


def _facts(d: documents_repo.DocumentRow) -> HeadFacts:
    deleted = d.superseded_at is not None
    return HeadFacts(
        d.version, deleted, d.superseded_at, d.user_id, d.doc_id, d.revision, {}, tuple(d.tags)
    )


def _removal_over(monkeypatch: pytest.MonkeyPatch, docs: _Deletes) -> None:
    """The removal's records stay in the `world` fixture; its facts read answers the rows
    of `docs`, and its delete is the real list delete, over `docs`."""

    async def head_facts(org: str, ns: str, uris: Any) -> dict[str, HeadFacts]:
        return {u: _facts(d) for u in uris if (d := docs.documents.get(u)) is not None}

    monkeypatch.setattr(app.document_state, "head_facts", head_facts)
    monkeypatch.setattr(app.writes, "handle_knowledge_bulk_delete", _LIST_DELETE)


def _write_once_after(monkeypatch: pytest.MonkeyPatch, module: Any, name: str) -> None:
    """One text write of the address commits right after the next call of `module.name`
    answers, and none after the calls that follow."""
    inner, written = getattr(module, name), []

    async def then_write(*a: Any, **kw: Any) -> Any:
        out = await inner(*a, **kw)
        if not written:
            written.append(await _upsert(SECOND))
        return out

    monkeypatch.setattr(module, name, then_write)


async def _remove_stored() -> app.RemoveResult:
    return await app.privacy_remove(
        "o",
        "n",
        [URI],
        cause="retention",
        source=None,
        pass_id="p1",
        actor=ACTOR,
        held=NoHolds(),
        decided=RETENTION,
    )


def _record(world: _World) -> tuple[str, str, int]:
    (rec,) = world.records(URI)
    return rec["state"], rec["doc_id"], rec["removed_version"]


# Fails when a removal tombstones the text a write committed at its address after the
# removal's reads, or when the removal asked again does not remove what is there then.
@pytest.mark.overtaken_check
@AUTHORITIES
async def test_a_removal_leaves_an_address_written_after_it_read_and_removes_it_when_asked_again(
    world: _World, monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    docs = _Deletes(monkeypatch, postgres=postgres)
    _removal_over(monkeypatch, docs)
    await _upsert(FIRST)
    first = docs.documents[URI]
    # After both of the removal's reads and its record, before its delete.
    _write_once_after(monkeypatch, store, "insert")
    with pytest.raises(HeadMoved) as refused:
        await _remove_stored()
    assert (refused.value.source_uri, refused.value.status_code) == (URI, 409)
    second = docs.documents[URI]
    assert second.superseded_at is None and second.doc_id != first.doc_id
    assert docs.live_text(URI) == {SECOND}
    assert docs.document_inserts == 2  # the two text writes: the delete wrote no row
    assert _record(world) == ("removed", first.doc_id, first.version)
    assert world.audits == []

    result = await _remove_stored()
    assert result.removed == [URI]
    assert docs.documents[URI].superseded_at is not None and docs.live(URI) == set()
    assert _record(world) == ("removed", second.doc_id, second.version)


# Fails when the repair of a purge tombstones the text a write committed at its address
# after the repair read the head.
@pytest.mark.overtaken_check
@AUTHORITIES
async def test_a_repair_leaves_a_head_written_after_it_read(
    world: _World, monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    docs = _Deletes(monkeypatch, postgres=postgres)
    _removal_over(monkeypatch, docs)
    await _upsert(FIRST)
    first = docs.documents[URI]
    await _remove_stored()
    docs.restore(URI)  # live again under its record
    assert docs.documents[URI].doc_id == first.doc_id
    world.audits.clear()
    records = [store.removal(r) for r in world.records(URI)]
    _write_once_after(monkeypatch, app.document_state, "head_facts")
    with pytest.raises(HeadMoved) as refused:
        await app.tombstone_again("o", "n", records, actor=ACTOR, pass_id="p2")
    assert (refused.value.source_uri, refused.value.status_code) == (URI, 409)
    head = docs.documents[URI]
    assert head.superseded_at is None and head.doc_id != first.doc_id
    assert docs.live_text(URI) == {SECOND}
    assert _record(world) == ("removed", first.doc_id, first.version)
    assert world.audits == []
