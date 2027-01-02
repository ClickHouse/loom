# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""knowledge.delete, the working-memory writes and memory.record.write over rows their
caller is not served (a document at the address under either name, a block's row under the
other name, a record of the key under the derived shadow) remove them on the request and
before the answer, as private work (`labels.remove_unserved`), so the request sends,
counts and answers what the same call over none of them does. The harness is
`test_hidden_removals_private`'s: each call runs in an HTTP request whose bag counts its
statements, and each statement the fakes take is noted with whether the request counted
it."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Any

import pytest

from server.core import label_scope, request_work
from server.knowledge.app import writes
from server.knowledge.domain import mark_notes
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.source_claims_fake import claims  # noqa: F401 — the module's source claims
from tests.unit.test_hidden_removals_private import (
    _call,
    _org_labelled,
    _Running,
    _same_request,
)
from tests.unit.test_label_one_document import world  # noqa: F401 — fixture
from tests.unit.test_record_write_cas import table  # noqa: F401 — fixture
from tests.unit.test_working_memory_pg import store  # noqa: F401 — fixture

# The refusal as written, before _noted_documents replaces it.
_HEAD_REFUSAL = writes.head_refusal
# The note of a guarded delete's `conflict` below a head ClickHouse does not hold.
_UNPUBLISHED = mark_notes.refusal_text("conflict_unpublished", uri="docs://plan.md")

# ------------------------------------------------------------------------ knowledge.delete


@pytest.mark.parametrize("served", [False, True], ids=["hidden alone", "beside a served one"])
async def test_a_document_delete_over_a_hidden_document_counts_as_one_over_none(
    world: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, served: bool
) -> None:
    """Fails when knowledge.delete, at an address that holds a document under the derived
    shadow the caller is not served, alone or beside the target's document it is served,
    removes that document as statements the request counts (its reads and its tombstone),
    or leaves it for after the answer, or answers, notes or logs otherwise than the same
    delete at an address with no such document. The document is removed before the
    answer."""
    from server.knowledge.store import documents as documents_repo
    from tests.unit import test_label_one_document as docs

    caplog.set_level(logging.WARNING)
    docs._scope(monkeypatch, served=False)
    running = _Running()
    get_one, delete_found = documents_repo.get_one, docs.writes._delete_found

    async def noted_get_one(org: str, namespace: str, uri: str, **kw: Any) -> Any:
        running.note(f"read {namespace}")
        return await get_one(org, namespace, uri, **kw)

    async def noted_delete(input: Any, namespace: str, *a: Any, **kw: Any) -> Any:
        running.note(f"tombstone {namespace}")
        return await delete_found(input, namespace, *a, **kw)

    monkeypatch.setattr(documents_repo, "get_one", noted_get_one)
    monkeypatch.setattr(docs.writes, "_delete_found", noted_delete)
    _noted_label_reads(world, monkeypatch, running)

    async def delete() -> Any:
        return (await docs._delete()).model_dump()

    def address(*names: str) -> None:
        world.live.clear()
        for name in names:
            world.put(docs._doc(name, 2 if name == docs.SHADOW else 1))

    target = [docs.NS] if served else []
    address(*target)
    _org_labelled(monkeypatch, True)  # the figures are held, in both worlds
    await _call(running, delete, caplog)
    address(*target, docs.SHADOW)
    hidden = await _call(running, delete, caplog)
    assert world.live == {} and (f"tombstone {docs.SHADOW}", False) in hidden.sent
    address(*target)
    none = await _call(running, delete, caplog)
    assert hidden.answer == none.answer and hidden.answer["deleted"] is served
    _same_request(hidden, none)
    assert hidden.withheld


@pytest.mark.parametrize("marked", [False, True], ids=["unmarked", "marked"])
async def test_a_document_delete_over_a_held_hidden_document_logs_it_from_no_request(
    world: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, marked: bool
) -> None:
    """Fails when knowledge.delete, at an address whose document under the derived shadow
    the caller is not served is under a legal hold, removes that document, or logs its
    failure under the request's id or not at all; or, in a request a mirror leg marked,
    whose diagnostics withhold lines, names the op, the count or the error's type, which
    tells a hold on a document the caller cannot read from a store failure: there the line
    is the fixed text alone."""
    from tests.unit import test_label_one_document as docs

    caplog.set_level(logging.WARNING)
    docs._scope(monkeypatch, served=False)
    world.put(docs._doc(docs.SHADOW, 2, "source:wiki"))
    world.held_sources.add("wiki")
    hidden = await _call(_Running(), docs._delete, caplog, marked=marked)
    assert list(world.live) == [docs.SHADOW] and hidden.logs == []
    line = (
        "a removal of rows a request is not served failed, and they stay for the next write "
        "or delete"
        if marked
        else "knowledge.delete: 1 row(s) the request is not served stay: LegalHoldError status 423"
    )
    assert hidden.apart == [line]


def _noted_label_reads(world: Any, monkeypatch: pytest.MonkeyPatch, running: _Running) -> None:
    """The label reads of the address under either name (`documents._newest_rows`, which
    `_newest` runs uncounted for a derived shadow), answered from the world's rows, a
    deleted one included, each noted on the running world: a delete served no document
    judges the address by them (`documents.moved_away`)."""
    from server.knowledge.store import documents as documents_repo

    async def newest_rows(
        org: str, namespace: str, uris: list[str], *_: Any, **__: Any
    ) -> dict[str, dict[str, Any]]:
        running.note(f"labels {namespace}")
        doc = world.live.get(namespace)
        return (
            {} if doc is None or doc.source_uri not in uris else {doc.source_uri: doc.model_dump()}
        )

    monkeypatch.setattr(documents_repo, "_newest_rows", newest_rows)


def _noted_documents(
    world: Any, monkeypatch: pytest.MonkeyPatch, running: _Running, *, authority: str
) -> dict[str, Any]:
    """The document world's reads, counts, head checks, refusals, governance removals,
    tombstones and label reads (`_noted_label_reads`), each noted on the running world.
    Returns, by namespace, the head Postgres holds above ClickHouse's copy at the address
    (a `DocumentHead`, none at first): the head check answers it, and ClickHouse's copy
    where there is none."""
    from server.core import pg
    from server.knowledge.store import chunks as knowledge_repo
    from server.knowledge.store import documents as documents_repo
    from server.knowledge.store.pg_documents import HeadUnpublished
    from tests.unit import test_label_one_document as docs

    above: dict[str, Any] = {}
    delete_found = docs.writes._delete_found
    removal = docs.writes.governance_journal.removal

    async def noted_get_one(
        org: str, namespace: str, uri: str, *, include_superseded: bool = False, **_: Any
    ) -> Any:
        running.note(f"read {namespace}")
        doc = world.live.get(namespace)
        return None if doc is None or (doc.superseded_at and not include_superseded) else doc

    async def noted_count(org: str, namespace: str, uri: str) -> int:
        """The address's active chunks under `namespace`, whichever document holds them."""
        running.note(f"count {namespace}")
        return world.chunks.get(namespace, 0)

    async def noted_heads(org: str, namespace: str, uris: list[str], **_: Any) -> Any:
        running.note(f"heads {namespace}")
        if namespace in above:
            return {docs.URI: above[namespace]}
        doc = world.live.get(namespace)
        if doc is None:
            return {}
        deleted = doc.superseded_at is not None
        return {doc.source_uri: documents_repo.DocumentHead(doc.version, "", "-", 2, deleted)}

    async def noted_refusal(org: str, namespace: str, uri: str) -> Exception:
        running.note(f"refusal {namespace}")
        return HeadUnpublished(uri)

    async def noted_delete(input: Any, namespace: str, *a: Any, **kw: Any) -> Any:
        running.note(f"tombstone {namespace}")
        return await delete_found(input, namespace, *a, **kw)

    @asynccontextmanager
    async def noted_removal(path: str, *a: Any, **kw: Any) -> Any:
        running.note(f"removal {kw['namespace']}")
        async with removal(path, *a, **kw) as filed:
            yield filed

    monkeypatch.setattr(documents_repo, "get_one", noted_get_one)
    monkeypatch.setattr(documents_repo, "document_heads", noted_heads)
    monkeypatch.setattr(knowledge_repo, "count_active_for_doc", noted_count)
    monkeypatch.setattr(docs.writes, "head_refusal", noted_refusal)
    monkeypatch.setattr(docs.writes, "_delete_found", noted_delete)
    monkeypatch.setattr(docs.writes.governance_journal, "removal", noted_removal)
    monkeypatch.setattr(pg, "enabled", lambda: authority == "postgres")
    _noted_label_reads(world, monkeypatch, running)
    return above


async def _delete_noting_labels() -> Any:
    """A served-none knowledge.delete's answer, with the labels the request noted for its
    audit rows and whether it touched a labelled row."""
    from tests.unit import test_label_one_document as docs

    out = (await docs._delete()).model_dump()
    return out, dict(request_work.row_labels() or {}), request_work.touched_labelled()


def _versioned_chunks(
    monkeypatch: pytest.MonkeyPatch, running: _Running, held: dict[str, dict[int, int]]
) -> None:
    """The address's active chunks, `held` by namespace and version (version: count), read
    and retired by version as the chunk store does, each statement noted on the running
    world: the delete's count (`count_active_for_doc`), the leftover and orphan counts
    (`count_active_by_uri`) and their retirements."""
    from server.knowledge.store import chunks as knowledge_repo

    def older(namespace: str, before: int | None = None) -> int:
        at = held.get(namespace, {})
        return sum(n for v, n in at.items() if before is None or v < before)

    def retire(namespace: str, before: int) -> None:
        at = held.get(namespace, {})
        for v in [v for v in at if v < before]:
            del at[v]

    async def count(org: str, namespace: str, uri: str) -> int:
        running.note(f"count {namespace}")
        return older(namespace)

    async def by_uri(org: str, namespace: str, uris: list[str], *, before_version: int) -> Any:
        running.note(f"leftovers {namespace}")
        n = older(namespace, before_version)
        return {uris[0]: n} if n else {}

    async def superseded(org: str, namespace: str, uri: str, **kw: Any) -> None:
        running.note(f"retire {namespace}")
        retire(namespace, kw["before_version"])

    async def superseded_many(org: str, namespace: str, cuts: dict[str, int], **_: Any) -> None:
        running.note(f"retire {namespace}")
        for cut in cuts.values():
            retire(namespace, cut)

    monkeypatch.setattr(knowledge_repo, "count_active_for_doc", count)
    monkeypatch.setattr(knowledge_repo, "count_active_by_uri", by_uri)
    monkeypatch.setattr(knowledge_repo, "mark_doc_superseded", superseded)
    monkeypatch.setattr(knowledge_repo, "mark_docs_superseded", superseded_many)


def _real_delete_found(monkeypatch: pytest.MonkeyPatch, running: _Running) -> None:
    """The delete's own steps over what it found (`writes._delete_found`, not the world's
    stand-in), noted as the world's are, with the pending governance record noted too."""
    from server.core import governance_journal
    from tests.unit import test_label_one_document as docs

    async def found(input: Any, namespace: str, *a: Any, **kw: Any) -> Any:
        running.note(f"tombstone {namespace}")
        return await docs._DELETE_FOUND(input, namespace, *a, **kw)

    async def record_pending() -> None:
        running.note("record")

    monkeypatch.setattr(docs.writes, "_delete_found", found)
    monkeypatch.setattr(governance_journal, "record_pending", record_pending)


@pytest.mark.parametrize("labelled", [True, False], ids=["labelled org", "org with no labels"])
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
@pytest.mark.parametrize("head", ["live", "deleted"])
async def test_a_document_delete_over_a_hidden_target_head_counts_as_one_over_none(
    world: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    head: str,
    authority: str,
    labelled: bool,
) -> None:
    """Fails when knowledge.delete served no document, at an address whose head under the
    namespace the call names is one the caller is not served (it carries a removal the
    caller does not hold), live or deleted, counts other statements than the same delete
    at an address with no document. That delete counts the chunk count and the head read
    of a missing document's steps, and under Postgres its check of the head; it counts no
    governance removal and no tombstone. Fails too when the delete answers otherwise,
    holds the store figures back by anything but the org, or notes a label for its audit
    rows. A live head is removed as private work once the delete's own steps answered; a
    deleted one is left as it is."""
    from tests.unit import test_label_one_document as docs

    caplog.set_level(logging.WARNING)
    docs._scope(monkeypatch, served=False, unheld="r9")
    _org_labelled(monkeypatch, labelled)
    running = _Running()
    _noted_documents(world, monkeypatch, running, authority=authority)
    hidden_head = docs._doc(docs.NS, 2, removed="r9")
    if head == "deleted":
        hidden_head = hidden_head.model_copy(update={"superseded_at": docs.SET_AT})
    world.put(hidden_head)
    world.chunks[docs.NS] = 3  # the hidden document's, never orphans
    hidden = await _call(running, _delete_noting_labels, caplog)
    # The live head goes in a removal of its own, which the request counts none of.
    went = [(f"removal {docs.NS}", False), (f"tombstone {docs.NS}", False)]
    assert [s for s in hidden.sent if s[0].split()[0] in ("removal", "tombstone")] == (
        went if head == "live" else []
    )
    assert world.live == ({} if head == "live" else {docs.NS: hidden_head})
    world.live.clear()
    world.chunks.clear()
    none = await _call(running, _delete_noting_labels, caplog)
    assert hidden.answer == none.answer
    assert (none.answer[0]["deleted"], none.answer[1:]) == (False, ({}, False))
    _same_request(hidden, none)
    assert (hidden.withheld, none.withheld) == (labelled, labelled)


# A head above the row the delete reads, at version 3, that the caller is not served: whether
# it is deleted, and the chunks ClickHouse holds at the address, by version.
_HIDDEN_HEADS = {
    "live": (False, {3: 3}),
    "metadata-edited": (False, {2: 3}),  # a metadata edit keeps version 2's chunks
    "deleted": (True, {2: 3}),  # left below its tombstone
}


@pytest.mark.parametrize("guarded", [False, True], ids=["unguarded", "guarded"])
@pytest.mark.parametrize("row", ["hidden row", "no row"])
@pytest.mark.parametrize("head", list(_HIDDEN_HEADS))
async def test_under_postgres_a_delete_below_a_hidden_head_clickhouse_does_not_hold_counts_as_one_over_none(
    world: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    head: str,
    row: str,
    guarded: bool,
) -> None:
    """Fails when knowledge.delete served no document, under the Postgres authority, at
    an address whose head under the namespace the call names is above the row its read
    found there (one ClickHouse does not hold, as after a restore that kept chunks and
    lost rows) and carries a removal the caller does not hold, refuses 409, reads what a
    refusal reads, counts or retires a chunk there, or answers or counts other than the
    same delete at an address that holds nothing. The chunks may be that head's own at any
    version: at its version, at an older one a metadata edit kept, or below its tombstone
    when it is deleted; they stay for whoever is served it. ClickHouse holds an older row
    of that hidden document there, or no row."""
    from server.knowledge.store import documents as documents_repo
    from tests.unit import test_label_one_document as docs

    caplog.set_level(logging.WARNING)
    docs._scope(monkeypatch, served=False, unheld="r9")
    _org_labelled(monkeypatch, True)
    running = _Running()
    above = _noted_documents(world, monkeypatch, running, authority="postgres")
    held: dict[str, dict[int, int]] = {}
    _versioned_chunks(monkeypatch, running, held)
    if row == "no row":
        # The delete's own steps; a hidden row's removal is the world's.
        _real_delete_found(monkeypatch, running)
    fields = {"expected_revision": 3} if guarded else {}

    async def delete() -> Any:
        return (await docs._delete(**fields)).model_dump()

    deleted, chunks = _HIDDEN_HEADS[head]
    if row == "hidden row":
        world.put(docs._doc(docs.NS, 2, removed="r9"))
    held[docs.NS] = dict(chunks)
    above[docs.NS] = documents_repo.DocumentHead(3, "", "-", 3, deleted, ("r9",))
    hidden = await _call(running, delete, caplog)
    assert held == {docs.NS: chunks}
    # No refusal's reads and no retirement; the older row ClickHouse holds goes to its
    # removal as private work, whose commit Postgres refuses over the head above it.
    assert [what for what, _ in hidden.sent if what.split()[0] in ("refusal", "retire")] == []
    assert [what for what, counted in hidden.sent if what.startswith("removal") and counted] == []
    world.live.clear()
    held.clear()
    above.clear()
    none = await _call(running, delete, caplog)
    assert hidden.answer == none.answer and hidden.answer["outcome"] == "unchanged"
    _same_request(hidden, none)


@pytest.mark.parametrize("guarded", [False, True], ids=["unguarded", "guarded"])
@pytest.mark.parametrize("row", ["hidden row", "no row"])
async def test_under_postgres_a_delete_below_a_served_head_clickhouse_does_not_hold_refuses(
    world: Any, monkeypatch: pytest.MonkeyPatch, row: str, guarded: bool
) -> None:
    """Fails when knowledge.delete served no document, under the Postgres authority, at
    an address whose head under the namespace the call names is above the row its read
    found there and is one the caller is served, answers as for no document: reads would
    serve that head once it is published, so the delete is refused 409, or answers
    `conflict` when guarded, before it records or retires anything. That `conflict` says
    in its note that reading again and sending the delete again change nothing, decided
    by the reads that give the 409 its reason."""
    from server.knowledge.store import documents as documents_repo
    from server.knowledge.store.pg_documents import HeadUnpublished
    from tests.unit import test_label_one_document as docs

    docs._scope(monkeypatch, served=False, unheld="r9")
    running = _Running()
    above = _noted_documents(world, monkeypatch, running, authority="postgres")
    if row == "hidden row":
        world.put(docs._doc(docs.NS, 2, removed="r9"))
    world.chunks[docs.NS] = 3
    above[docs.NS] = documents_repo.DocumentHead(3, "", "-", 3, False, ())
    if guarded:
        out = (await docs._delete(expected_revision=3)).model_dump()
        assert (out["outcome"], out["conflict"], out["deleted"]) == ("conflict", True, False)
        assert out.get("note") == _UNPUBLISHED
    else:
        with pytest.raises(HeadUnpublished):
            await docs._delete()
    # The refusal's reads decide the guarded answer's note, as the unguarded one's reason.
    assert ("refusal c", False) in running.world.sent
    assert world.chunks == {docs.NS: 3} and docs.NS not in world.acted


@pytest.mark.parametrize("guarded", [False, True], ids=["unguarded", "guarded"])
async def test_under_postgres_a_served_row_below_a_head_clickhouse_does_not_hold_refuses_whatever_its_label(
    world: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, guarded: bool
) -> None:
    """Fails when knowledge.delete of a live document its caller is served, under the
    Postgres authority, below a head ClickHouse does not hold (one the read of the
    document leaves out), answers, counts, logs or leaves the address otherwise when the
    caller is not served that head (it carries a removal the caller does not hold) than
    when it is. The address holds one head under the name, so the row's tombstone could
    land only over that head, deleting a version no read serves: both refuse 409
    `head_unpublished` at the tombstone's commit, or answer `conflict` naming the row read
    when guarded, with the note that reading again changes nothing, and delete, record and
    retire nothing, the head included."""
    from server.knowledge.store import documents as documents_repo
    from server.knowledge.store.pg_documents import HeadMoved
    from tests.unit import test_label_one_document as docs

    caplog.set_level(logging.WARNING)
    docs._scope(monkeypatch, served=False, unheld="r9")
    _org_labelled(monkeypatch, True)
    running = _Running()
    above = _noted_documents(world, monkeypatch, running, authority="postgres")
    held: dict[str, dict[int, int]] = {}
    _versioned_chunks(monkeypatch, running, held)
    _real_delete_found(monkeypatch, running)
    monkeypatch.setattr(docs.writes, "head_refusal", _HEAD_REFUSAL)  # as written
    served = docs._doc(docs.NS, 1)

    async def insert_one(row: dict[str, Any], *, over: int, **_: Any) -> None:
        """The commit, which refuses a tombstone over a row below the head."""
        running.note(f"commit {row['namespace']}")
        assert above[docs.NS].version > over
        raise HeadMoved(docs.URI)

    async def head_versions(org: str, namespace: str, uris: Any) -> dict[str, int]:
        running.note(f"head version {namespace}")
        return {docs.URI: above[namespace].version}

    async def head_columns(org: str, namespace: str, uris: Any, *_: Any, **__: Any) -> Any:
        running.note(f"head row {namespace}")  # the read leaves the head out
        return {docs.URI: {"source_uri": docs.URI, "version": served.version}}

    monkeypatch.setattr(documents_repo, "insert_one", insert_one)
    monkeypatch.setattr(documents_repo, "head_versions", head_versions)
    monkeypatch.setattr(documents_repo, "head_columns", head_columns)
    fields = {"expected_revision": served.revision} if guarded else {}

    async def delete() -> Any:
        try:
            return (await docs._delete(**fields)).model_dump()
        except HeadMoved as refused:
            return type(refused).__name__, refused.to_detail()

    def address(removed: tuple[str, ...]) -> None:
        world.live.clear()
        world.put(served)
        held[docs.NS] = {1: 3}
        above[docs.NS] = documents_repo.DocumentHead(2, "", "-", 2, False, removed)

    address(("r9",))
    hidden = await _call(running, delete, caplog)
    assert (world.live, held) == ({docs.NS: served}, {docs.NS: {1: 3}})
    address(())
    seen = await _call(running, delete, caplog)
    assert hidden.answer == seen.answer
    if guarded:
        assert (seen.answer["outcome"], seen.answer["current"]["revision"]) == ("conflict", 1)
        assert seen.answer.get("note") == _UNPUBLISHED
    else:
        assert seen.answer[0] == "HeadUnpublished"
        assert seen.answer[1]["reason"] == "head_unpublished"
    _same_request(hidden, seen)
    assert (f"commit {docs.NS}", True) in hidden.sent
    went = ("retire", "record", "leftovers")
    assert [what for what, _ in hidden.sent if what.split()[0] in went] == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary (clickhouse-local)")
@pytest.mark.parametrize("leftovers", [2, 0], ids=["leftover chunks", "no leftover chunks"])
async def test_under_postgres_a_served_tombstone_below_a_hidden_head_counts_as_the_tombstone_with_no_chunks(
    world: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, leftovers: int
) -> None:
    """Fails when knowledge.delete served no document, under the Postgres authority, over
    a deleted document it is served whose row ClickHouse holds below a head it does not
    hold, one carrying a removal the caller does not hold whose chunks and catalog row
    ClickHouse holds, counts or retires a chunk there, or answers or counts otherwise than
    the same delete over that deleted document alone with no chunks. Both run its delete
    again: the governance removal and the catalog read of the datasets up to its version,
    answered as not deleted with no chunks. The chunks there, the head's own and any left
    below the tombstone, stay for whoever is served the head; its catalog row adds no read
    of the snapshots to keep and no delete (`datasets._ids` reads up to the version
    retired)."""
    from server.knowledge.store import datasets as datasets_repo
    from server.knowledge.store import documents as documents_repo
    from server.knowledge.store import pg_datasets
    from tests.unit import test_label_one_document as docs

    caplog.set_level(logging.WARNING)
    docs._scope(monkeypatch, served=False, unheld="r9")
    _org_labelled(monkeypatch, True)
    running = _Running()
    above = _noted_documents(world, monkeypatch, running, authority="postgres")
    held: dict[str, dict[int, int]] = {}
    _versioned_chunks(monkeypatch, running, held)
    _real_delete_found(monkeypatch, running)
    catalog: list[str] = []  # the rows ClickHouse's dataset catalog holds, as inserts

    class Catalog(LocalCH):
        """The dataset catalog on clickhouse-local, whose deletes are noted, not run."""

        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> Any:
            running.note("catalog " + sql.split(" FROM ")[0].removeprefix("SELECT DISTINCT "))
            return await super().query_all(sql, params, **kw)

        async def execute(self, sql: str, params: Any = None, **_: Any) -> int:
            running.note(sql.split(" WHERE ")[0])
            return 0

    forget = datasets_repo.forget_published

    async def forget_published(org: str, namespace: str, through: dict[str, int]) -> None:
        running.note(f"forget {namespace} through {through}")
        await forget(org, namespace, through)

    async def pg_forget(*_: Any) -> tuple[set[str], set[int]]:
        running.note("pg catalog")
        return set(), set()

    monkeypatch.setattr(datasets_repo, "forget_published", forget_published)
    monkeypatch.setattr(
        datasets_repo, "_default_client", lambda: Catalog(ddl("datasets"), *catalog)
    )
    monkeypatch.setattr(pg_datasets, "forget_published", pg_forget)

    def address(*, hidden_head: bool) -> None:
        """The served deleted document at version 1; with the hidden head, its leftover
        chunks and Postgres's head at version 2, whose chunks and catalog row ClickHouse
        holds."""
        world.live.clear()
        world.put(docs._doc(docs.NS, 1).model_copy(update={"superseded_at": docs.SET_AT}))
        held[docs.NS] = {}
        above.clear()
        catalog.clear()
        if hidden_head:
            held[docs.NS] = {1: leftovers, 2: 3} if leftovers else {2: 3}
            above[docs.NS] = documents_repo.DocumentHead(2, "", "-", 2, False, ("r9",))
            catalog.append(
                "INSERT INTO loom.datasets (org, namespace, source_uri, dataset_id,"
                f" doc_version, snapshot_id, version) VALUES ('{docs.ORG}', '{docs.NS}',"
                f" '{docs.URI}', 'ds_hidden', 2, 20, 1)"
            )

    address(hidden_head=True)
    stored = dict(held[docs.NS])
    hidden = await _call(running, _delete_noting_labels, caplog)
    assert held == {docs.NS: stored}
    address(hidden_head=False)
    alone = await _call(running, _delete_noting_labels, caplog)
    assert hidden.answer == alone.answer
    assert (alone.answer[0]["deleted"], alone.answer[0]["chunks_tombstoned"]) == (False, 0)
    _same_request(hidden, alone)
    assert (f"removal {docs.NS}", True) in alone.sent and ("record", True) in alone.sent
    assert ("forget c through {'docs://plan.md': 1}", True) in alone.sent
    unsent = ("leftovers", "retire", "refusal")
    assert [what for what, _ in hidden.sent if what.split()[0] in unsent] == []


# ------------------------------------------------------------- working memory, ClickHouse


def _noted_ch(monkeypatch: pytest.MonkeyPatch, ch: Any, running: _Running) -> None:
    insert, query_all = ch.insert, ch.query_all

    async def noted_insert(name: str, rows: list[dict[str, Any]]) -> None:
        for row in rows:
            running.note(f"insert {row['namespace']} {'tombstone' if row['tombstoned_at'] else ''}")
        await insert(name, rows)

    async def noted_all(sql: str, params: Any = None) -> list[dict[str, Any]]:
        running.note("query " + " ".join(sql.split())[:40])
        return await query_all(sql, params)

    monkeypatch.setattr(ch, "insert", noted_insert)
    monkeypatch.setattr(ch, "query_all", noted_all)


@pytest.mark.parametrize("op", ["set", "delete"])
async def test_a_block_write_over_a_hidden_row_under_the_other_name_counts_as_one_over_none(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, op: str
) -> None:
    """Fails when a working-memory write or delete of a block whose only live row is under
    the derived shadow and hidden from the caller sends that row's tombstone as a statement
    the request counts (on a write, a second insert; on a delete, its only one), or leaves
    it for after the answer, or answers otherwise than the same call over a block with no
    row. The row is tombstoned, above its version, before the answer, under the lease the
    call holds."""
    from server.memory.api.models_working_memory import (
        WorkingMemoryDeleteInput,
        WorkingMemorySetInput,
    )
    from server.memory.app import working_memory as wm
    from tests.unit import test_working_memory_labels as blocks

    caplog.set_level(logging.WARNING)
    ch = blocks._CH([])
    blocks._env(monkeypatch, ch, admitted=False)
    running = _Running()
    _noted_ch(monkeypatch, ch, running)

    async def call() -> Any:
        if op == "set":
            out = await wm.handle_working_memory_set(
                WorkingMemorySetInput(**blocks.IDENTITY, content="fresh"), label=blocks._label()
            )
            return out.model_dump(exclude={"version"})
        out = await wm.handle_working_memory_delete(WorkingMemoryDeleteInput(**blocks.IDENTITY))
        return out.model_dump()

    _org_labelled(monkeypatch, True)  # the figures are held, in both worlds
    await _call(running, call, caplog)
    hidden_row = blocks._row(blocks.SHADOW, 9, "secret", entries=blocks.R1)
    ch.rows = [hidden_row]
    ch.events.clear()
    hidden = await _call(running, call, caplog)
    [tombstone] = [r for r in ch.inserted if r["namespace"] == blocks.SHADOW]
    assert tombstone["tombstoned_at"] is not None and tombstone["version"] > 9
    ch.rows = []
    none = await _call(running, call, caplog)
    assert hidden.answer == none.answer
    _same_request(hidden, none)
    assert hidden.withheld
    assert (f"insert {blocks.SHADOW} tombstone", False) in hidden.sent


# -------------------------------------------------------------- working memory, Postgres


@pytest.mark.parametrize("op", ["set", "delete"])
async def test_under_postgres_a_block_write_over_a_hidden_shadow_row_counts_as_one_over_none(
    store: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, op: str
) -> None:
    """Fails when a working-memory write stored under the namespace, or a delete, of a
    block whose only row is under the derived shadow and hidden from the caller deletes
    that row in the request's transaction (a statement a block with no row does not
    send), or leaves it for after the answer, or answers otherwise than the same call over
    no row. The row is deleted, in a transaction of its own, before the answer."""
    from server.memory.api.models_working_memory import (
        WorkingMemoryDeleteInput,
        WorkingMemorySetInput,
    )
    from server.memory.app import working_memory as wm
    from tests.unit import test_working_memory_pg as pgwm

    caplog.set_level(logging.WARNING)
    pgwm._labelled(monkeypatch)
    running = _Running()
    run = store._run

    def noted(sql: str) -> None:
        running.note(" ".join(sql.split())[:30])
        run(sql)

    monkeypatch.setattr(store, "_run", noted)

    async def call(key: str) -> Any:
        if op == "set":
            out = await wm.handle_working_memory_set(
                WorkingMemorySetInput(**pgwm.IDENTITY, block_key=key, content="plain"),
                label=pgwm._label(),
            )
            return out.model_dump(exclude={"version", "block_key"})
        out = await wm.handle_working_memory_delete(
            WorkingMemoryDeleteInput(**pgwm.IDENTITY, block_key=key)
        )
        return out.model_dump(exclude={"block_key"})

    await wm.handle_working_memory_set(
        WorkingMemorySetInput(**pgwm.IDENTITY, block_key="notes", content="secret"),
        label=pgwm._label("r1#0"),
    )
    monkeypatch.setattr(label_scope, "_loader", None)  # a reader of `n` alone
    _org_labelled(monkeypatch, True)  # the figures are held, in both worlds
    await _call(running, lambda: call("warm"), caplog)
    hidden = await _call(running, lambda: call("notes"), caplog)
    assert pgwm.SHADOW_KEY not in store.rows
    none = await _call(running, lambda: call("other"), caplog)
    assert hidden.answer == none.answer
    _same_request(hidden, none)
    assert hidden.withheld
    assert any(what.startswith("DELETE") and not counted for what, counted in hidden.sent)


@pytest.mark.parametrize("op", ["set", "delete"])
async def test_under_postgres_a_hidden_shadow_row_written_since_its_read_stays(
    store: Any, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when the removal of a hidden shadow row that a working-memory write stored
    under the namespace, or a delete, leaves deletes the row after another writer moved it
    since the call read it: the removal runs in a transaction of its own after the call's,
    and a row written between the two is not one the call removes. The row stays at the
    version the other writer stored."""
    from server.memory.api.models_working_memory import (
        WorkingMemoryDeleteInput,
        WorkingMemorySetInput,
    )
    from server.memory.app import labels
    from server.memory.app import working_memory as wm
    from tests.unit import test_working_memory_pg as pgwm

    pgwm._labelled(monkeypatch)
    await wm.handle_working_memory_set(
        WorkingMemorySetInput(**pgwm.IDENTITY, block_key="notes", content="secret"),
        label=pgwm._label("r1#0"),
    )
    monkeypatch.setattr(label_scope, "_loader", None)  # a reader of `n` alone
    remove = labels.remove_unserved

    async def moved_first(name: str, count: int, work: Any, **kw: Any) -> None:
        # Another writer's commit lands between the call's transaction and the removal's.
        store.rows[pgwm.SHADOW_KEY]["version"] += 1
        await remove(name, count, work, **kw)

    monkeypatch.setattr(labels, "remove_unserved", moved_first)
    moved = store.rows[pgwm.SHADOW_KEY]["version"] + 1
    with request_work.http_owner({}), request_work.bind(request_work.RequestWork()):
        if op == "set":
            await wm.handle_working_memory_set(
                WorkingMemorySetInput(**pgwm.IDENTITY, block_key="notes", content="plain"),
                label=pgwm._label(),
            )
        else:
            await wm.handle_working_memory_delete(
                WorkingMemoryDeleteInput(**pgwm.IDENTITY, block_key="notes")
            )
    row = store.rows.get(pgwm.SHADOW_KEY, {})
    assert (row.get("content"), row.get("version")) == ("secret", moved)


# ---------------------------------------------------------------------- memory.record.write


async def test_a_record_write_over_a_hidden_shadow_record_counts_as_one_over_none(
    table: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a keyed record write, whose key holds an active record under the derived
    shadow that the caller is not served, supersedes that record as a statement the
    request counts, or leaves it for after the answer, or answers otherwise than a write at
    a key with no such record. The record is superseded before the answer, ahead of the
    record the write stores."""
    from server.memory.app import records
    from server.memory.store import records as records_store
    from server.memory.store.records import ActiveRecord
    from tests.unit import test_record_write_cas as cas

    caplog.set_level(logging.WARNING)
    running = _Running()
    supersede, insert = table.supersede, table.insert

    async def active(org: str, namespace: str, schema: str, key: str, **kw: Any) -> list[Any]:
        running.note("query active records")
        rows = [
            r
            for r in table.rows
            if (r["schema_name"], r["memory_key"], r["status"]) == (schema, key, "active")
        ]
        return [
            ActiveRecord(
                r["record_id"],
                None,
                r["record_json"],
                r["created_at"],
                namespace=r["namespace"],
                version=r["version"],
                input_namespaces=tuple(r["input_namespaces"]),
                label_set_id=r["label_set_id"],
            )
            for r in rows
        ]

    async def noted_supersede(org: str, namespace: str, *a: Any, **kw: Any) -> None:
        running.note(f"supersede {namespace}")
        await supersede(org, namespace, *a, **kw)

    async def noted_insert(table_name: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        running.note(f"insert {table_name}")
        await insert(table_name, rows, **kw)

    hidden_set = label_scope.label_identity(["r1#0"], 0)

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        # The shadow's sets were read whole, and the caller reads none of them.
        loaded = {"notes~derived": frozenset({hidden_set})}
        return label_scope.LabelScope(targets=targets, loaded=loaded)

    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(records_store, "active_records_of_key", active)
    monkeypatch.setattr(records, "supersede_active_record", noted_supersede)
    monkeypatch.setattr(table, "insert", noted_insert)

    async def write(key: str) -> Any:
        out = await records.write_record(cas._input(memory_key=key))
        return out.model_dump(exclude={"record_id", "memory_key"})

    _org_labelled(monkeypatch, True)  # the figures are held, in both worlds
    await _call(running, lambda: write("warm"), caplog)
    table.rows.append(
        {
            "org": "acme",
            "namespace": "notes~derived",
            "schema_name": "contact",
            "memory_key": "k",
            "record_id": "22222222-2222-2222-2222-222222222222",
            "record_json": "{}",
            "created_at": None,
            "status": "active",
            "version": 9,
            "valid_to": None,
            "source_class": "",
            "input_namespaces": ["r1#0"],
            "label_set_id": hidden_set,
        }
    )
    hidden = await _call(running, lambda: write("k"), caplog)
    assert [r["status"] for r in table.rows if r["namespace"] == "notes~derived"] == ["superseded"]
    none = await _call(running, lambda: write("other"), caplog)
    assert hidden.answer == none.answer
    _same_request(hidden, none)
    assert hidden.withheld
    assert ("supersede notes~derived", False) in hidden.sent
    assert request_work.current() is None
