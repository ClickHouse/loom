"""A text write, a metadata edit or a delete of an address whose head ClickHouse does not
hold, under the Postgres authority: a read of the document leaves such a head out, so the
write is answered before it stores, embeds or inserts anything (409 `reason:
"head_unpublished"`, or a `conflict` with its note for a write with `expected_revision`),
and a metadata edit or a delete carries the reason only where the head is one that read
leaves out."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from typing import Any

import pytest

from server.core import diagnostics, errors, label_scope, naming, pg, request_work
from server.core.label_scope import LabelScope
from server.core.pg_lease import PublicationPending
from server.core.store import governance_outbox
from server.knowledge.api.models_knowledge import (
    KnowledgeAddInput,
    KnowledgeBulkAddInput,
    KnowledgeBulkDeleteInput,
    KnowledgeDeleteInput,
    KnowledgeUpdateMetadataInput,
    KnowledgeUpsertInput,
)
from server.knowledge.app import screening
from server.knowledge.app import source_worker_turns as turns
from server.knowledge.app import writes as kh
from server.knowledge.app.anchoring import AnchorOutcome
from server.knowledge.domain import mark_notes, screen, write_outcome
from server.knowledge.store import chunks as knowledge_repo
from server.knowledge.store import datasets as datasets_repo
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import pg_documents
from server.knowledge.store.pg_documents import HeadMoved
from tests.unit.document_store_fake import chunk_key
from tests.unit.test_knowledge_bulk_entry_labels import calls as calls  # the fixture
from tests.unit.test_knowledge_write_claims import _Claimed

ONE = "doc://made-up/one"
TWO = "doc://made-up/two"
HEAD = 1_000  # the version of a head the read of the document leaves out
REMOVAL = "r9"  # a removal entry of the target that a labelled case's caller does not hold
# The handlers as written, for a case that takes the label stand-ins of `calls`.
UPSERT, BULK_ADD = kh.handle_knowledge_upsert, kh.handle_knowledge_bulk_add

Op = Callable[..., Awaitable[Any]]


class _Kept(_Claimed):
    """`_Claimed` under the Postgres authority with `kept`, the heads a read of the
    document leaves out, each at its version: the reads of head facts answer them, the
    read of the document does not, and the commit refuses a write that read a lower
    version, as `pg_documents.commit` does. Any other source's head is at its row's
    version."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(monkeypatch)
        self.postgres = True
        monkeypatch.setattr(pg, "enabled", lambda: True)
        self.kept: dict[str, int] = {}
        self.kept_removed: dict[str, tuple[str, ...]] = {}  # the removals a kept head carries
        self.kept_revision: dict[str, int] = {}  # the revision a kept head's text was written as
        self.kept_deleted: set[str] = set()  # the kept heads that are deleted ones
        self.commits = 0  # how many commits were sent
        # How many of them private work sent inside a request (`labels.unserved_apart`),
        # which `commits` leaves out.
        self.commits_apart = 0
        self.head_reads = 0  # how many times the heads' versions were read
        # How many times the heads' facts (`document_heads`) or the newest rows'
        # columns (`head_columns`) were read.
        self.head_rows = 0

    async def head_versions(self, org: str, namespace: str, uris: Any) -> dict[str, int]:
        self.head_reads += 1
        rows = {u: self.documents[u].version for u in uris if u in self.documents}
        return rows | {u: self.kept[u] for u in uris if u in self.kept}

    async def head_columns(self, *args: Any, **kw: Any) -> dict[str, dict[str, Any]]:
        self.head_rows += 1
        return await super().head_columns(*args, **kw)

    async def document_heads(
        self, org: str, namespace: str, uris: list[str], **kw: Any
    ) -> dict[str, documents_repo.DocumentHead]:
        self.head_rows += 1
        heads = await super().document_heads(org, namespace, uris, **kw)
        return heads | {
            u: documents_repo.DocumentHead(
                self.kept[u],
                "",
                "-",
                self.kept_revision.get(u, 0),
                deleted=u in self.kept_deleted,
                reach_removed=self.kept_removed.get(u, ()),
            )
            for u in uris
            if u in self.kept
        }

    async def insert_many(self, rows: list[Any], **kw: Any) -> int:
        if diagnostics.codes_only():
            self.commits_apart += 1
        else:
            self.commits += 1
        for row in rows:
            uri = row["source_uri"]
            if self.kept.get(uri, 0) > kw["over"].get(uri, 0):
                raise HeadMoved(uri)
        return await super().insert_many(rows, **kw)

    def counts(self) -> tuple[int, int, int]:
        """Texts the embedder received, chunk rows inserted, own chunk versions retired."""
        return len(self.embedder.texts), len(self.chunks), len(self.own_retirements)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Kept:
    return _Kept(monkeypatch)


@pytest.fixture
def records(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The governance records a removal writes."""
    written: list[dict[str, Any]] = []

    async def insert(rows: list[dict[str, Any]], **_: Any) -> None:
        written.extend(rows)

    monkeypatch.setattr(governance_outbox, "insert_pg", insert)
    monkeypatch.setattr(governance_outbox, "insert_ch", insert)
    return written


def _upsert_body(content: str, uri: str = ONE, **more: Any) -> KnowledgeUpsertInput:
    return KnowledgeUpsertInput(
        org="org-a", namespace="a", source_uri=uri, content=content, title="T", **more
    )


async def _upsert(content: str = "new text", uri: str = ONE, **more: Any) -> Any:
    return await kh.handle_knowledge_upsert(_upsert_body(content, uri, **more))


async def _add(content: str = "new text", uri: str = ONE, **more: Any) -> Any:
    body = KnowledgeAddInput(
        org="org-a", namespace="a", source_uri=uri, content=content, title="T", **more
    )
    return await kh.handle_knowledge_add(body)


async def _bulk_add(*entries: dict[str, Any]) -> Any:
    body = KnowledgeBulkAddInput(org="org-a", namespace="a", entries=list(entries))
    return await kh.handle_knowledge_bulk_add(body)


def _entry(uri: str, content: str, **more: Any) -> dict[str, Any]:
    return {"source_uri": uri, "content": content, "title": "T", **more}


async def _delete(**more: Any) -> Any:
    body = KnowledgeDeleteInput(org="org-a", namespace="a", source_uri=ONE, **more)
    return await kh.handle_knowledge_delete(body)


async def _edit(**more: Any) -> Any:
    """knowledge.update_metadata of ONE: a new title, beside what `more` sends."""
    body = KnowledgeUpdateMetadataInput(
        org="org-a", namespace="a", source_uri=ONE, title="New title", **more
    )
    return await kh.handle_knowledge_update_metadata(body)


async def _bulk_delete() -> Any:
    body = KnowledgeBulkDeleteInput(org="org-a", namespace="a", source_uris=[ONE, TWO])
    return await kh.handle_knowledge_bulk_delete(body)


async def _bulk_delete_op() -> Any:
    """knowledge.bulk_delete as its op's handler runs it, under the caller's label scope."""
    body = KnowledgeBulkDeleteInput(org="org-a", namespace="a", source_uris=[ONE, TWO])
    return await kh.handle_knowledge_bulk_delete_op(body)


WRITES = pytest.mark.parametrize("write", [_upsert, _add])
DELETES = pytest.mark.parametrize("delete", [_delete, _bulk_delete, _bulk_delete_op])
OLDER = pytest.mark.parametrize("older", [False, True], ids=["no row", "an older live row"])


def _leaves_out_a_head(store: _Kept, *, older: bool) -> None:
    """The address has a head a read of the document leaves out, over no row or, with
    `older`, over a live row at revision 1."""
    if older:
        asyncio.run(_upsert("first text"))
    store.kept[ONE] = HEAD


def _replaced_after_its_first_read(store: _Kept, monkeypatch: pytest.MonkeyPatch) -> None:
    """Another write replaces the head of the address once its version was read."""
    head_versions = store.head_versions

    async def replaced_after_the_first(org: str, namespace: str, uris: Any) -> dict[str, int]:
        found = await head_versions(org, namespace, uris)
        store.kept[ONE] = HEAD + 1
        return found

    monkeypatch.setattr(documents_repo, "head_versions", replaced_after_the_first)


def _head_reads_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every read of the heads' versions fails from here on."""

    async def fails(org: str, namespace: str, uris: Any) -> dict[str, int]:
        raise RuntimeError("made-up")

    monkeypatch.setattr(documents_repo, "head_versions", fails)


def _refusal(run: Coroutine[Any, Any, Any]) -> HeadMoved:
    with pytest.raises(HeadMoved) as refused:
        asyncio.run(run)
    return refused.value


def _names_the_reason(error: HeadMoved, uri: str = ONE) -> None:
    """The 409 of a head ClickHouse does not hold: its class, code, reason and text."""
    assert isinstance(error, pg_documents.HeadUnpublished)
    assert error.status_code == 409 and error.source_uri == uri
    detail = error.to_detail()
    assert detail["code"] == "PRECONDITION_FAILED"
    assert detail["reason"] == "head_unpublished"
    assert "retry_after_s" not in detail
    message = detail["message"]
    assert repr(uri) in message
    assert "--restored clickhouse" in message and "--restored postgres" in message
    answered = errors.classified(detail, error.status_code)
    assert (answered["category"], answered["retryable"]) == ("input", False)


@WRITES
@OLDER
def test_an_unguarded_text_write_over_an_unpublished_head_is_refused_before_it_embeds(
    store: _Kept, write: Op, older: bool
) -> None:
    """Fails when the write embeds its text, inserts a chunk or sends its commit before
    it is refused, or when the refusal carries no reason."""
    _leaves_out_a_head(store, older=older)
    before, commits = store.counts(), store.commits
    _names_the_reason(_refusal(write()))
    assert store.counts() == before
    assert store.commits == commits
    live = store.documents.get(ONE)
    assert (live.content if live else None) == ("first text" if older else None)


def test_the_refusal_is_the_same_each_time_it_is_sent_and_stores_nothing(store: _Kept) -> None:
    """Fails when a repeat of the refused write embeds or inserts anything."""
    _leaves_out_a_head(store, older=True)
    before = store.counts()
    for _ in range(3):
        _names_the_reason(_refusal(_upsert()))
        assert store.counts() == before


@OLDER
def test_a_guarded_text_write_over_an_unpublished_head_answers_conflict_before_it_embeds(
    store: _Kept, older: bool
) -> None:
    """Fails when a write that names the revision a read serves embeds before it answers
    `conflict`, or when its note tells the caller to read the document again."""
    _leaves_out_a_head(store, older=older)
    before, commits = store.counts(), store.commits
    out = asyncio.run(_upsert(expected_revision=1 if older else 0))
    assert store.counts() == before
    assert store.commits == commits
    assert (out.outcome, out.written, out.conflict) == ("conflict", False, True)
    assert out.current == write_outcome.live_of(store.documents.get(ONE)).current()
    assert out.revision == (1 if older else 0)
    assert out.note == mark_notes.refusal_text("conflict_unpublished", uri=ONE)


def test_a_guard_on_another_revision_keeps_its_own_note(store: _Kept) -> None:
    """Fails when the note of a head the read leaves out reaches a write whose
    `expected_revision` is not the revision a read serves: the guard answers that one."""
    _leaves_out_a_head(store, older=True)
    before = store.counts()
    out = asyncio.run(_upsert(expected_revision=7))
    assert store.counts() == before
    assert (out.outcome, out.written, out.conflict) == ("conflict", False, True)
    assert out.note == mark_notes.conflict_note(ONE, out.current, expected=7)


def test_a_bulk_add_with_an_unguarded_entry_over_an_unpublished_head_is_refused_whole_before_it_embeds(
    store: _Kept,
) -> None:
    """Fails when a list embeds an entry or inserts a chunk before the entry over the
    head refuses the call."""
    store.kept[ONE] = HEAD
    before, commits = store.counts(), store.commits
    refused = _refusal(_bulk_add(_entry(ONE, "text of one"), _entry(TWO, "text of two")))
    _names_the_reason(refused)
    assert store.counts() == before
    assert store.commits == commits
    assert TWO not in store.documents


def test_a_bulk_add_names_the_first_unguarded_address_in_address_order(store: _Kept) -> None:
    """Fails when the refusal of a list names another address than the first, in address
    order, of its unguarded entries over such a head."""
    store.kept |= {ONE: HEAD, TWO: HEAD}
    refused = _refusal(_bulk_add(_entry(TWO, "text of two"), _entry(ONE, "text of one")))
    _names_the_reason(refused, ONE)


def test_a_bulk_add_writes_the_other_entries_beside_a_guarded_entry_over_an_unpublished_head(
    store: _Kept,
) -> None:
    """Fails when the guarded entry over the head is embedded or leaves a chunk row, or
    answers a `conflict` that does not say reading again and sending the call again change
    nothing, or when the entry beside it is not written or carries that note."""
    store.kept[ONE] = HEAD
    out = asyncio.run(
        _bulk_add(_entry(ONE, "text of one", expected_revision=0), _entry(TWO, "text of two"))
    )
    by_uri = {o.source_uri: o for o in out.outcomes}
    assert (by_uri[ONE].outcome, by_uri[ONE].written, by_uri[ONE].conflict) == (
        "conflict",
        False,
        True,
    )
    assert by_uri[ONE].current == write_outcome.NOTHING_LIVE.current()
    assert by_uri[ONE].note == mark_notes.refusal_text("conflict_unpublished", uri=ONE)
    assert (by_uri[TWO].outcome, by_uri[TWO].written, by_uri[TWO].note) == ("published", True, "")
    assert len(store.embedder.texts) == 1 and "text of two" in store.embedder.texts[0]
    assert {c["source_uri"] for c in store.chunks} == {TWO}
    assert store.own_retirements == []
    assert store.documents[TWO].content == "text of two" and ONE not in store.documents


def test_a_guarded_bulk_add_entry_of_an_older_live_row_notes_an_unpublished_head_and_another_revision_does_not(
    store: _Kept,
) -> None:
    """Fails when a guarded entry that names the revision a read serves, below a head the
    read of the document leaves out, answers a `conflict` without the note that reading
    again and sending the call again change nothing, or when an entry whose
    `expected_revision` is not the live revision carries it, over such a head too: the
    guard answers that one first, and reading again gives the caller the revision a read
    serves."""
    _leaves_out_a_head(store, older=True)
    asyncio.run(_upsert("text of two", uri=TWO))
    store.kept[TWO] = HEAD
    served, before = dict(store.documents), store.counts()
    out = asyncio.run(
        _bulk_add(
            _entry(ONE, "new text of one", expected_revision=1),
            _entry(TWO, "new text of two", expected_revision=7),
        )
    )
    by_uri = {o.source_uri: o for o in out.outcomes}
    for uri in (ONE, TWO):
        assert (by_uri[uri].outcome, by_uri[uri].written, by_uri[uri].conflict) == (
            "conflict",
            False,
            True,
        )
        assert by_uri[uri].current == write_outcome.live_of(served[uri]).current()
        assert by_uri[uri].revision == 1
    assert by_uri[ONE].note == mark_notes.refusal_text("conflict_unpublished", uri=ONE)
    assert by_uri[TWO].note == ""
    assert out.written == [] and store.counts() == before and store.documents == served


def test_a_head_gone_at_the_second_read_is_left_to_the_commit(
    store: _Kept, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a head above its row at the first read alone refuses the write: one
    deleted since is no head the read of the document left out."""
    store.kept[ONE] = HEAD
    head_versions = store.head_versions

    async def gone_after_the_first(org: str, namespace: str, uris: Any) -> dict[str, int]:
        found = await head_versions(org, namespace, uris)
        store.kept.pop(ONE, None)
        return found

    monkeypatch.setattr(documents_repo, "head_versions", gone_after_the_first)
    out = asyncio.run(_upsert())
    assert (out.outcome, out.written) == ("published", True)
    assert store.head_reads == 2
    assert store.documents[ONE].content == "new text"


def test_a_head_at_another_version_at_the_second_read_is_left_to_the_commit(
    store: _Kept, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a head another write replaced between the two reads is answered as one
    the read left out: the commit refuses that write, with the text of a moved head."""
    store.kept[ONE] = HEAD
    _replaced_after_its_first_read(store, monkeypatch)
    before = store.counts()
    refused = _refusal(_upsert())
    assert not isinstance(refused, pg_documents.HeadUnpublished)
    assert "reason" not in refused.to_detail()
    assert store.commits == 1
    assert store.counts()[0] == before[0] + 1


def test_a_write_over_a_head_at_its_rows_version_reads_the_heads_once(store: _Kept) -> None:
    """Fails when a write that is not refused reads the heads' versions a second time, or
    when a head at the version of its row refuses it."""
    asyncio.run(_upsert("first text"))
    store.head_reads = 0
    out = asyncio.run(_upsert("second text"))
    assert (out.outcome, out.written) == ("published", True)
    assert store.head_reads == 1


@DELETES
def test_a_delete_over_an_unpublished_head_names_the_reason(store: _Kept, delete: Op) -> None:
    """Fails when a delete refused for a head the read of the document leaves out
    carries no reason, or deletes or retires anything."""
    store.kept[ONE] = HEAD
    _names_the_reason(_refusal(delete()))
    assert store.documents == {} and store.commits == 0
    assert store.retired == set() and store.own_retirements == []


def _lacks_the_removal(monkeypatch: pytest.MonkeyPatch) -> None:
    """The request's label scope of the target leaves out a row that carries REMOVAL."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={"a": (REMOVAL,)})

    monkeypatch.setattr(label_scope, "_loader", loader)


def _filed(records: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    """Each governance record's kind, namespace and body."""
    return [(r["kind"], r["namespace"], r["body"]) for r in records]


@pytest.mark.parametrize("below", [False, True], ids=["no row", "a hidden row below"])
def test_a_bulk_delete_answers_an_unpublished_head_its_caller_is_not_served_as_no_document(
    store: _Kept, monkeypatch: pytest.MonkeyPatch, records: list[dict[str, Any]], below: bool
) -> None:
    """ONE's head is one the read of the document leaves out, and carries a removal the
    caller does not hold, over no row or over a row the caller is not served either.
    Fails when `knowledge.bulk_delete` refuses the call 409 over that head, which the same
    call over an empty ONE never does, so the refusal tells the caller a document it
    cannot read is there: the call answers, commits, retires and records what the call
    over an empty address does. The row below, which the call removes after its pass as
    private work, stays, its tombstone refused by the head above it."""
    _lacks_the_removal(monkeypatch)
    store.apart[naming.shadow_of("a")] = {}  # the target's derived shadow holds nothing

    def answered() -> Any:
        with request_work.http_owner({}), request_work.bind(request_work.RequestWork()):
            return asyncio.run(_bulk_delete_op()).model_dump()

    empty = answered()
    filed, commits = _filed(records), store.commits
    records.clear()
    if below:
        asyncio.run(_upsert("first text"))
        row = store.documents[ONE].model_copy(update={"reach_removed": [REMOVAL]})
        store.documents[ONE] = row
        commits = store.commits
    store.kept[ONE], store.kept_removed[ONE] = HEAD, (REMOVAL,)
    assert answered() == empty
    assert (_filed(records), store.commits) == (filed, commits)
    assert store.commits_apart == (1 if below else 0)
    assert store.retired == set() and store.own_retirements == []
    assert store.documents == ({ONE: row} if below else {})


def test_a_bulk_delete_deletes_again_a_served_tombstone_below_a_head_it_is_not_served(
    store: _Kept, monkeypatch: pytest.MonkeyPatch, records: list[dict[str, Any]]
) -> None:
    """ONE's row is a tombstone the caller is served, with chunks still live below it,
    and its head is one the read of the document leaves out that carries a removal the
    caller does not hold. Fails when the call leaves that tombstone as it is, or counts or
    retires those chunks: it deletes the tombstone again as the same call does with no
    head above it and no chunk at ONE, so the answer, the chunks retired, the versions
    whose datasets go, the governance records and the commits match that call's, and the
    chunks stay for whoever is served the head."""
    _lacks_the_removal(monkeypatch)
    forgotten: list[tuple[str, dict[str, int]]] = []

    async def forget_published(org: str, namespace: str, retired: dict[str, int]) -> None:
        forgotten.append((namespace, dict(retired)))

    monkeypatch.setattr(datasets_repo, "forget_published", forget_published)
    asyncio.run(_upsert("first text"))
    row = store.documents[ONE]
    tombstone = row.model_copy(update={"superseded_at": row.ingested_at})
    store.documents[ONE] = tombstone
    below = [c for c in store.chunks if c["source_uri"] == ONE]
    store.chunks = [c for c in store.chunks if c["source_uri"] != ONE]
    before = set(store.retired)

    def call() -> tuple[Any, ...]:
        out = asyncio.run(_bulk_delete_op()).model_dump()
        seen = (out, store.retired - before, list(forgotten), _filed(records), store.commits)
        forgotten.clear()
        records.clear()
        return seen

    alone = call()
    store.chunks.extend(below)
    store.kept[ONE], store.kept_removed[ONE] = HEAD, (REMOVAL,)
    assert below and call() == alone
    assert alone[0]["deleted"][0]["chunks_tombstoned"] == 0 and alone[2] == [
        ("a", {ONE: tombstone.version})
    ]
    assert store.documents[ONE] == tombstone
    assert not {chunk_key(c) for c in below} & store.retired


@pytest.mark.parametrize(
    "deleted", [False, True], ids=["a live head served from older chunks", "a deleted head"]
)
def test_a_bulk_delete_answers_and_retires_no_chunk_under_a_head_it_is_not_served(
    store: _Kept,
    monkeypatch: pytest.MonkeyPatch,
    records: list[dict[str, Any]],
    deleted: bool,
) -> None:
    """ONE holds no document row in ClickHouse, and its head is one the read of the
    document leaves out that carries a removal the caller does not hold. ClickHouse holds
    chunks of ONE below that head's version and older than the orphan age: those a live
    head written as revision 3 and edited since without new text still serves, which
    carry that revision, or the leftovers below a deleted head's tombstone, and an older
    orphan that records no revision. Fails when the call answers or retires any of them:
    the answer, the chunks retired, the governance records and the commits match the
    same call's over an address that holds no chunk, and the chunks stay for whoever is
    served the head."""
    _lacks_the_removal(monkeypatch)

    async def mark_docs_superseded(
        org: str, namespace: str, superseded: dict[str, int], *, when: Any
    ) -> None:
        for uri, below in superseded.items():
            store._retire(uri, below, when)

    monkeypatch.setattr(knowledge_repo, "mark_docs_superseded", mark_docs_superseded)

    def call() -> tuple[Any, ...]:
        out = asyncio.run(_bulk_delete_op()).model_dump()
        seen = (out, set(store.retired), _filed(records), store.commits)
        records.clear()
        return seen

    empty = call()
    revised = {"chunk_metadata": json.dumps({"revision": 3})}
    held = [{"namespace": "a", "source_uri": ONE, "doc_version": v, **revised} for v in (5, 6)]
    held.append({"namespace": "a", "source_uri": ONE, "doc_version": 1})
    store.chunks.extend(held)
    store.kept[ONE], store.kept_removed[ONE], store.kept_revision[ONE] = HEAD, (REMOVAL,), 3
    if deleted:
        store.kept_deleted.add(ONE)
    assert call() == empty
    assert empty[0]["deleted"][0]["chunks_tombstoned"] == 0 and empty[1] == set()


def test_a_bulk_delete_beside_a_live_document_leaves_the_chunks_below_a_head_it_is_not_served(
    store: _Kept, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TWO holds a live document the caller is served, and ONE's row is a tombstone the
    caller is served, with chunks still live below it, under a head the read of the
    document leaves out that carries a removal the caller does not hold. Fails when the
    call answers or retires ONE's chunks, which also writes the governance record on its
    own before TWO's commit instead of on the way out after it: the answer, the chunks
    retired, the versions whose datasets go, each record with the commits sent before it
    and the commits match the same call's with no head above ONE and no chunk there, and
    ONE's chunks stay."""
    _lacks_the_removal(monkeypatch)
    forgotten: list[tuple[str, dict[str, int]]] = []
    written: list[tuple[str, int]] = []  # each record's body, the commits sent before it

    async def forget_published(org: str, namespace: str, retired: dict[str, int]) -> None:
        forgotten.append((namespace, dict(retired)))

    async def insert(rows: list[dict[str, Any]], **_: Any) -> None:
        written.extend((r["body"], store.commits) for r in rows)

    monkeypatch.setattr(datasets_repo, "forget_published", forget_published)
    monkeypatch.setattr(governance_outbox, "insert_pg", insert)
    monkeypatch.setattr(governance_outbox, "insert_ch", insert)
    asyncio.run(_upsert("first text"))
    asyncio.run(_upsert("other text", uri=TWO))
    row = store.documents[ONE]
    tombstone = row.model_copy(update={"superseded_at": row.ingested_at})
    store.documents[ONE] = tombstone
    below = [c for c in store.chunks if c["source_uri"] == ONE]
    docs, chunks = dict(store.documents), [c for c in store.chunks if c["source_uri"] != ONE]
    retired = set(store.retired)
    written.clear()

    def call(extra: list[dict[str, Any]]) -> tuple[Any, ...]:
        store.documents, store.chunks, store.retired = dict(docs), [*chunks, *extra], set(retired)
        commits = store.commits
        out = asyncio.run(_bulk_delete_op()).model_dump()
        seen = (
            out,
            store.retired - retired,
            list(forgotten),
            [(body, n - commits) for body, n in written],
            store.commits - commits,
        )
        forgotten.clear()
        written.clear()
        return seen

    alone = call([])
    store.kept[ONE], store.kept_removed[ONE] = HEAD, (REMOVAL,)
    assert below and call(below) == alone
    assert alone[0]["deleted"][0]["chunks_tombstoned"] == 0
    assert alone[2] == [("a", {ONE: tombstone.version, TWO: docs[TWO].version})]
    assert [n for _, n in alone[3]] == [1] and alone[4] == 1, "after TWO's commit"
    assert not {chunk_key(c) for c in below} & store.retired


def test_a_bulk_delete_refuses_an_unpublished_head_its_caller_is_served(
    store: _Kept, monkeypatch: pytest.MonkeyPatch, records: list[dict[str, Any]]
) -> None:
    """Under the same label scope, ONE's head left out by the read carries only a removal
    the caller holds. Fails when the call answers over it as over an empty address: the
    caller is served that head, and the call is refused 409 `head_unpublished` before it
    commits, retires or records anything."""
    _lacks_the_removal(monkeypatch)
    store.kept[ONE], store.kept_removed[ONE] = HEAD, ("r1",)
    _names_the_reason(_refusal(_bulk_delete_op()))
    assert store.documents == {} and store.commits == 0
    assert store.retired == set() and records == []


@DELETES
def test_a_delete_refused_for_a_head_a_full_read_serves_keeps_the_answer_of_a_moved_head(
    store: _Kept, monkeypatch: pytest.MonkeyPatch, delete: Op
) -> None:
    """Fails when a delete names the reason for a head a write committed between its read
    of the document and its read of the head: a read of the document serves that one."""
    asyncio.run(_upsert("first text"))
    landed = store.documents.pop(ONE)
    document_heads = store.document_heads

    async def a_write_lands(org: str, namespace: str, uris: list[str], **kw: Any) -> Any:
        store.documents[ONE] = landed
        return await document_heads(org, namespace, uris, **kw)

    monkeypatch.setattr(documents_repo, "document_heads", a_write_lands)
    commits = store.commits
    refused = _refusal(delete())
    assert not isinstance(refused, pg_documents.HeadUnpublished)
    assert "reason" not in refused.to_detail()
    assert refused.message == f"{ONE!r} was written by another request after this one read it"
    assert store.documents[ONE] == landed and store.commits == commits
    assert store.retired == set() and store.own_retirements == []


def test_a_single_delete_of_an_older_live_row_over_an_unpublished_head_names_the_reason(
    store: _Kept, records: list[dict[str, Any]]
) -> None:
    """Fails when a single delete whose tombstone the commit refused over a head the read
    of the document leaves out carries no reason, or deletes, retires or records
    anything."""
    _leaves_out_a_head(store, older=True)
    served, commits = store.documents[ONE], store.commits
    _names_the_reason(_refusal(_delete()))
    assert store.commits == commits + 1  # the tombstone's, refused
    assert store.documents == {ONE: served}
    assert store.retired == set() and store.own_retirements == []
    assert records == []


def test_a_single_delete_of_an_older_live_row_keeps_the_answer_of_a_moved_head(
    store: _Kept, monkeypatch: pytest.MonkeyPatch, records: list[dict[str, Any]]
) -> None:
    """Fails when a single delete whose tombstone the commit refused names the reason for
    a head another write replaced since: that head is at another version after the read
    of the row than before it."""
    _leaves_out_a_head(store, older=True)
    _replaced_after_its_first_read(store, monkeypatch)
    served, commits = store.documents[ONE], store.commits
    refused = _refusal(_delete())
    assert type(refused) is HeadMoved
    assert "reason" not in refused.to_detail()
    assert refused.message == f"{ONE!r} was written by another request after this one read it"
    assert store.commits == commits + 1
    assert store.documents == {ONE: served}
    assert store.retired == set() and store.own_retirements == []
    assert records == []


@pytest.mark.parametrize("moved", [False, True], ids=["unpublished head", "moved head"])
def test_a_guarded_single_delete_of_an_older_live_row_notes_an_unpublished_head_and_not_a_moved_one(
    store: _Kept, monkeypatch: pytest.MonkeyPatch, records: list[dict[str, Any]], moved: bool
) -> None:
    """Fails when a guarded single delete that names the revision a read serves, whose
    tombstone the commit refused over a head above that row, is refused with a 409,
    deletes, retires or records anything, or notes the wrong head. Over a head the read of
    the document leaves out, its `conflict` says that reading again and sending the delete
    again change nothing, as an unguarded one's 409 carries its reason; over one another
    write replaced since, it says nothing, since a read serves that write once it lands,
    as that 409 carries no reason. Both name the row the delete read, from the head's
    version read before and after a read of the document."""
    _leaves_out_a_head(store, older=True)
    if moved:
        _replaced_after_its_first_read(store, monkeypatch)
    served, commits, reads = store.documents[ONE], store.commits, store.head_reads
    out = asyncio.run(_delete(expected_revision=1))
    assert (out.outcome, out.deleted, out.written, out.conflict) == ("conflict", False, False, True)
    assert out.current == write_outcome.live_of(served).current() and out.revision == 1
    unpublished = mark_notes.refusal_text("conflict_unpublished", uri=ONE)
    assert out.note == ("" if moved else unpublished)
    assert store.commits == commits + 1 and store.head_reads == reads + 2
    assert store.documents == {ONE: served}
    assert store.retired == set() and store.own_retirements == []
    assert records == []


def test_a_guarded_delete_on_another_revision_keeps_its_conflict_without_the_note(
    store: _Kept, records: list[dict[str, Any]]
) -> None:
    """Fails when the note of a head the read of the document leaves out reaches a delete
    whose `expected_revision` is not the revision a read serves, or when that delete reads
    the heads or sends a commit: the guard answers it first, and reading again gives the
    caller the revision a read serves, as for a text write's guard on another revision."""
    _leaves_out_a_head(store, older=True)
    served, commits = store.documents[ONE], store.commits
    reads, rows = store.head_reads, store.head_rows
    out = asyncio.run(_delete(expected_revision=7))
    assert (out.outcome, out.deleted, out.written, out.conflict) == ("conflict", False, False, True)
    assert out.current == write_outcome.live_of(served).current() and out.revision == 1
    assert out.note == ""
    assert store.commits == commits
    assert (store.head_reads, store.head_rows) == (reads, rows)
    assert store.documents == {ONE: served}
    assert store.retired == set() and store.own_retirements == [] and records == []


@pytest.mark.parametrize("expected", [0, 3])
def test_a_guarded_delete_with_no_live_row_over_an_unpublished_head_answers_conflict_with_its_note(
    store: _Kept, records: list[dict[str, Any]], expected: int
) -> None:
    """Fails when a guarded delete at an address with no live row, below a head the read
    of the document leaves out, is refused with a 409, sends a commit, deletes, retires or
    records anything, or answers a `conflict` that does not say reading again and sending
    the delete again change nothing: a read answers no document until the head is
    published, whatever revision the delete names."""
    store.kept[ONE] = HEAD
    out = asyncio.run(_delete(expected_revision=expected))
    assert (out.outcome, out.deleted, out.written, out.conflict) == ("conflict", False, False, True)
    assert out.current == write_outcome.NOTHING_LIVE.current() and out.revision == 0
    assert out.note == mark_notes.refusal_text("conflict_unpublished", uri=ONE)
    assert store.documents == {} and store.commits == 0
    assert store.retired == set() and store.own_retirements == [] and records == []


async def _list_add() -> Any:
    return await _bulk_add(_entry(ONE, "text of one"), _entry(TWO, "text of two"))


@pytest.mark.parametrize("call", [_upsert, _add, _list_add, _delete, _bulk_delete, _bulk_delete_op])
def test_a_head_read_that_fails_raises_out_of_the_call_and_nothing_is_stored(
    store: _Kept, monkeypatch: pytest.MonkeyPatch, records: list[dict[str, Any]], call: Op
) -> None:
    """Fails when a write or a delete goes on, or answers, after its read of the head's
    version failed: a write reads it first, a delete to choose its refusal."""
    store.kept[ONE] = HEAD
    _head_reads_fail(monkeypatch)
    before, commits = store.counts(), store.commits
    with pytest.raises(RuntimeError, match="made-up"):
        asyncio.run(call())
    assert store.counts() == before and store.commits == commits
    assert store.documents == {}
    assert store.retired == set() and records == []


def test_a_head_read_that_fails_after_a_refused_tombstone_leaves_no_removal_record(
    store: _Kept, monkeypatch: pytest.MonkeyPatch, records: list[dict[str, Any]]
) -> None:
    """Fails when a single delete whose tombstone the commit refused keeps the record of
    its removal while it reads the head's version to choose its refusal: that read runs
    inside the removal, which writes on its way out the record a failed read left."""
    _leaves_out_a_head(store, older=True)
    _head_reads_fail(monkeypatch)
    served, commits = store.documents[ONE], store.commits
    with pytest.raises(RuntimeError, match="made-up"):
        asyncio.run(_delete())
    assert store.commits == commits + 1  # the tombstone's, refused
    assert store.documents == {ONE: served}
    assert store.retired == set() and store.own_retirements == []
    assert records == []


def test_a_guarded_write_under_a_label_scope_names_the_row_the_scope_admits(store: _Kept) -> None:
    """Fails when the `conflict` of a guarded write over such a head names a live row the
    label scope of its request does not admit: it answers as over no document."""
    _leaves_out_a_head(store, older=True)
    removal = "b#1:public"  # a removal entry the row carries and the request does not hold
    store.documents[ONE] = store.documents[ONE].model_copy(update={"reach_removed": [removal]})
    scope = LabelScope(targets=("a",), unheld={"a": (removal,)})
    before, commits = store.counts(), store.commits
    body = KnowledgeUpsertInput(
        org="org-a",
        namespace="a",
        source_uri=ONE,
        content="new text",
        title="T",
        expected_revision=0,
    )
    out = asyncio.run(kh.handle_knowledge_upsert(body, scope=scope))
    assert store.counts() == before and store.commits == commits
    assert (out.outcome, out.written, out.conflict) == ("conflict", False, True)
    assert out.current == write_outcome.NOTHING_LIVE.current()
    assert (out.revision, out.doc_id) == (0, "")
    assert out.note == mark_notes.refusal_text("conflict_unpublished", uri=ONE)


@pytest.mark.parametrize("expected", [None, 1], ids=["unguarded", "guarded"])
def test_a_reindex_alone_over_an_unpublished_head_names_the_reason(
    store: _Kept, expected: int | None
) -> None:
    """Fails when a `knowledge.update_metadata` that asks `reindex` and changes nothing
    else answers anything but the refusal of the write it sends, or embeds for it. With
    `expected_revision` at the revision a read serves, it stores no row of its own and its
    reindex is an upsert without `expected_revision`, so it answers that refusal too, not a
    `conflict`."""
    _leaves_out_a_head(store, older=True)
    before, commits = store.counts(), store.commits
    edit = KnowledgeUpdateMetadataInput(
        org="org-a", namespace="a", source_uri=ONE, reindex=True, expected_revision=expected
    )
    _names_the_reason(_refusal(kh.handle_knowledge_update_metadata(edit)))
    assert store.counts() == before and store.commits == commits
    assert store.documents[ONE].content == "first text"


def test_an_unguarded_metadata_edit_over_an_unpublished_head_names_the_reason(
    store: _Kept,
) -> None:
    """Fails when a metadata edit of an older live row, whose row the commit refused over
    a head the read of the document leaves out, carries no reason or stores anything: a
    fresh read and a repeat change nothing until the head is published."""
    _leaves_out_a_head(store, older=True)
    served, commits = store.documents[ONE], store.commits
    _names_the_reason(_refusal(_edit()))
    assert store.commits == commits + 1  # the edit's row, refused
    assert store.documents == {ONE: served}


def test_an_unguarded_metadata_edit_keeps_the_answer_of_a_moved_head(
    store: _Kept, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a metadata edit whose row the commit refused names the reason for a head
    another write replaced since: that head is at another version after the read of the
    row than before it, and a read serves it once it lands."""
    _leaves_out_a_head(store, older=True)
    _replaced_after_its_first_read(store, monkeypatch)
    served, commits = store.documents[ONE], store.commits
    refused = _refusal(_edit())
    assert type(refused) is HeadMoved
    assert "reason" not in refused.to_detail()
    assert store.commits == commits + 1
    assert store.documents == {ONE: served}


@pytest.mark.parametrize("moved", [False, True], ids=["unpublished head", "moved head"])
def test_a_guarded_metadata_edit_of_an_older_live_row_notes_an_unpublished_head_and_not_a_moved_one(
    store: _Kept, monkeypatch: pytest.MonkeyPatch, moved: bool
) -> None:
    """Fails when a guarded metadata edit that names the revision a read serves, whose row
    the commit refused over a head above that row, is refused with a 409, stores anything
    or notes the wrong head. Over a head the read of the document leaves out, its
    `conflict` says that reading again and sending the call again change nothing, as an
    unguarded one's 409 carries its reason; over one another write replaced since, it says
    nothing, as that 409 carries no reason. Both name the row the edit read, from the
    head's version read before and after a read of the document."""
    _leaves_out_a_head(store, older=True)
    if moved:
        _replaced_after_its_first_read(store, monkeypatch)
    served, commits, reads = store.documents[ONE], store.commits, store.head_reads
    out = asyncio.run(_edit(expected_revision=1))
    assert (out.outcome, out.updated, out.written, out.conflict) == (
        "conflict",
        False,
        False,
        True,
    )
    assert out.current == write_outcome.live_of(served).current() and out.revision == 1
    unpublished = mark_notes.refusal_text("conflict_unpublished", uri=ONE)
    assert out.note == ("" if moved else unpublished)
    assert out.title == served.title
    assert store.commits == commits + 1 and store.head_reads == reads + 2
    assert store.documents == {ONE: served}


def test_a_guarded_metadata_edit_on_another_revision_keeps_its_conflict_without_the_note(
    store: _Kept,
) -> None:
    """Fails when the note of a head the read of the document leaves out reaches a
    metadata edit whose `expected_revision` is not the revision a read serves, or when
    that edit reads the head's version or sends a commit: the guard answers it first."""
    _leaves_out_a_head(store, older=True)
    served, commits, reads = store.documents[ONE], store.commits, store.head_reads
    out = asyncio.run(_edit(expected_revision=7))
    assert (out.outcome, out.written, out.conflict) == ("conflict", False, True)
    assert out.current == write_outcome.live_of(served).current() and out.revision == 1
    assert out.note == ""
    assert (store.commits, store.head_reads) == (commits, reads)
    assert store.documents == {ONE: served}


@pytest.mark.parametrize("guarded", [False, True], ids=["unguarded", "guarded"])
def test_a_metadata_edit_below_an_unpublished_head_answers_alike_whatever_the_heads_label(
    store: _Kept, monkeypatch: pytest.MonkeyPatch, guarded: bool
) -> None:
    """Fails when a metadata edit of a live row its caller is served, below a head the
    read of the document leaves out, answers or reads otherwise when that head carries a
    removal the caller does not hold than when it carries none: the row's commit is
    refused over either, and the reads that choose the answer take no label scope."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={"a": ("r9",)})

    monkeypatch.setattr(label_scope, "_loader", loader)
    _leaves_out_a_head(store, older=True)
    fields = {"expected_revision": 1} if guarded else {}

    def edit(removed: tuple[str, ...]) -> tuple[Any, int, int, int]:
        store.kept_removed[ONE] = removed
        commits, reads, rows = store.commits, store.head_reads, store.head_rows
        try:
            answer = asyncio.run(_edit(**fields)).model_dump()
        except HeadMoved as refused:
            answer = (type(refused).__name__, refused.to_detail())
        sent = store.commits - commits, store.head_reads - reads, store.head_rows - rows
        return answer, *sent

    hidden, seen = edit(("r9",)), edit(())
    assert hidden == seen
    unpublished = mark_notes.refusal_text("conflict_unpublished", uri=ONE)
    if guarded:
        assert (seen[0]["outcome"], seen[0]["note"]) == ("conflict", unpublished)
    else:
        assert seen[0][1]["reason"] == "head_unpublished"


def test_a_guarded_bulk_add_entry_written_alone_answers_its_conflict_with_the_note(
    store: _Kept, calls: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a guarded entry written alone under a label, over a head the read of the
    document leaves out, answers anything but a `conflict` whose note says that reading
    again and sending the call again change nothing, or is embedded, or when an entry
    written alone on another revision carries the note its write alone answers: an
    entry's note is that one alone, as the batch's entries answer it."""
    monkeypatch.setattr(kh, "handle_knowledge_upsert", UPSERT)
    monkeypatch.setattr(kh, "handle_knowledge_bulk_add", BULK_ADD)
    store.kept[ONE] = HEAD
    three = "doc://made-up/three"
    body = KnowledgeBulkAddInput(
        org="org-a",
        namespace="a",
        entries=[
            _entry(ONE, "text of one", labels=["b"], expected_revision=0),
            _entry(TWO, "text of two"),
            _entry(three, "text of three", labels=["b"], expected_revision=5),
        ],
    )
    out = asyncio.run(kh.handle_knowledge_bulk_add_op(body))
    by_uri = {o.source_uri: o for o in out.outcomes}
    for uri in (ONE, three):
        assert (by_uri[uri].outcome, by_uri[uri].written, by_uri[uri].conflict) == (
            "conflict",
            False,
            True,
        )
        assert by_uri[uri].current == write_outcome.NOTHING_LIVE.current()
    assert by_uri[ONE].note == mark_notes.refusal_text("conflict_unpublished", uri=ONE)
    assert by_uri[three].note == ""
    assert (by_uri[TWO].outcome, by_uri[TWO].written, by_uri[TWO].note) == ("published", True, "")
    assert len(store.embedder.texts) == 1 and "text of two" in store.embedder.texts[0]
    assert ONE not in store.documents


def test_a_bulk_add_asks_only_about_the_entries_it_would_write(store: _Kept) -> None:
    """Fails when a list refuses, or answers `conflict`, for an entry over such a head
    that it would not write (one the served row already holds), or reads the heads'
    versions more than once for a call that writes over none."""
    _leaves_out_a_head(store, older=True)
    store.head_reads = 0
    out = asyncio.run(
        _bulk_add(_entry(ONE, "first text", expected_revision=1), _entry(TWO, "text of two"))
    )
    by_uri = {o.source_uri: o for o in out.outcomes}
    assert (by_uri[ONE].outcome, by_uri[ONE].written, by_uri[ONE].conflict) == (
        "unchanged",
        False,
        False,
    )
    assert (by_uri[TWO].outcome, by_uri[TWO].written) == ("published", True)
    assert store.head_reads == 1
    assert store.documents[ONE].content == "first text"
    assert store.documents[TWO].content == "text of two"


def test_a_bulk_add_entry_written_alone_answers_the_refusal_as_its_own_outcome(
    store: _Kept, calls: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an unguarded entry written alone under a label over such a head refuses
    the call, is embedded, or answers no reason, or when the plain entry beside it is not
    written."""
    monkeypatch.setattr(kh, "handle_knowledge_upsert", UPSERT)
    monkeypatch.setattr(kh, "handle_knowledge_bulk_add", BULK_ADD)
    store.kept[ONE] = HEAD
    body = KnowledgeBulkAddInput(
        org="org-a",
        namespace="a",
        entries=[_entry(ONE, "text of one", labels=["b"]), _entry(TWO, "text of two")],
    )
    out = asyncio.run(kh.handle_knowledge_bulk_add_op(body))
    by_uri = {o.source_uri: o for o in out.outcomes}
    assert (by_uri[ONE].outcome, by_uri[ONE].written) == ("refused", False)
    refused = by_uri[ONE].refused
    assert (refused.code, refused.reason) == ("PRECONDITION_FAILED", "head_unpublished")
    assert repr(ONE) in refused.message
    assert (by_uri[TWO].outcome, by_uri[TWO].written) == ("published", True)
    assert len(store.embedder.texts) == 1 and "text of two" in store.embedder.texts[0]
    assert store.documents[TWO].content == "text of two" and ONE not in store.documents


def test_a_source_workers_batch_reads_no_head_version_and_its_commit_decides(store: _Kept) -> None:
    """Fails when a source worker's batch reads the heads' versions or is answered before
    its commit, which decides."""
    store.kept[ONE] = HEAD

    @contextlib.asynccontextmanager
    async def guard() -> AsyncIterator[None]:
        yield

    text = "text of one"
    batch = kh.SourceBatch(
        author="worker",
        review_route=turns.WORKER_PUT_BATCH,
        commit_guard=guard,
        screens={
            ONE: screening.Screened(text, "T", "", screen.NO_EDITS, (), (), (), (), 0, 0, False)
        },
    )
    body = KnowledgeBulkAddInput(org="org-a", namespace="a", entries=[_entry(ONE, text)])
    commits, reads = store.commits, store.head_reads
    refused = _refusal(kh.store_source_batch(body, batch))
    assert type(refused) is HeadMoved and "reason" not in refused.to_detail()
    assert store.commits == commits + 1 and store.head_reads == reads
    assert ONE not in store.documents


def test_a_guarded_write_the_served_row_holds_answers_unchanged_over_an_unpublished_head(
    store: _Kept,
) -> None:
    """Fails when a write with `expected_revision` whose text the served revision holds
    is refused or answers `conflict` over such a head: it stores nothing and sends no
    commit, so the comparison a commit makes does not reach it."""
    _leaves_out_a_head(store, older=True)
    before, commits, reads = store.counts(), store.commits, store.head_reads
    out = asyncio.run(_upsert("first text", expected_revision=1))
    assert store.counts() == before
    assert store.commits == commits
    assert (out.outcome, out.written, out.conflict) == ("unchanged", False, False)
    assert store.head_reads == reads + 1


def test_a_delete_of_a_shadow_document_asks_about_the_shadows_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the delete of a document stored in the derived shadow, gone since the
    pair's read, asks whether its read left out a head under the target name: a target
    head above the shadow document's version refuses the delete for nothing, and a head
    under the shadow that the read left out is missed. A head read under the shadow
    carries no label set, so it refuses even when it carries a removal the request does
    not hold."""
    shadow = naming.shadow_of("a")
    asked: list[tuple[str, dict[str, int]]] = []
    refused: list[str] = []

    async def count_active(org: str, namespace: str, uri: str) -> int:
        return 0

    async def get_one(org: str, namespace: str, uri: str, **kw: Any) -> None:
        return None

    async def heads_above(
        org: str, namespace: str, read: dict[str, int]
    ) -> dict[str, documents_repo.DocumentHead]:
        asked.append((namespace, read))
        return {ONE: documents_repo.DocumentHead(1, "", "-", 1, False, ("r9",))}

    async def head_refusal(org: str, namespace: str, uri: str) -> HeadMoved:
        refused.append(namespace)
        return HeadMoved(uri)

    monkeypatch.setattr(kh.knowledge_repo, "count_active_for_doc", count_active)
    monkeypatch.setattr(kh.documents_repo, "get_one", get_one)
    monkeypatch.setattr(kh, "_heads_above", heads_above)
    monkeypatch.setattr(kh, "head_refusal", head_refusal)
    body = KnowledgeDeleteInput(org="org-a", namespace="a", source_uri=ONE)
    scope = LabelScope(targets=("a",), unheld={"a": ("r9",)})
    _refusal(kh._delete(body, "route", shadow, scope=scope))
    assert asked == [(shadow, {ONE: 0})] and refused == [shadow]


def test_a_bulk_add_not_yet_published_carries_its_answer_and_rebuilds_the_unchanged(
    store: _Kept, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a batch that is committed but not yet published answers no outcomes, drops
    the chunks of the rows it committed, or leaves the sent links of an entry that
    settled `unchanged` unapplied: the caller is told not to repeat the call."""
    asyncio.run(_upsert("text of one"))
    insert, effects = documents_repo.insert_many, []

    async def unpublished(rows: list[Any], **kw: Any) -> int:
        await insert(rows, **kw)
        raise PublicationPending

    async def after(ctxs: Any) -> list[AnchorOutcome]:
        effects.append([c.source_uri for c in ctxs])
        return [AnchorOutcome() for _ in ctxs]

    monkeypatch.setattr(documents_repo, "insert_many", unpublished)
    monkeypatch.setattr(kh.document_effects, "after_publish_many", after)
    retired = len(store.own_retirements)
    body = KnowledgeBulkAddInput(
        org="org-a",
        namespace="a",
        replace=True,
        entries=[_entry(ONE, "text of one", derived_from=[]), _entry(TWO, "text of two")],
    )
    with pytest.raises(PublicationPending) as told:
        asyncio.run(kh.handle_knowledge_bulk_add(body))
    out = told.value.answer
    assert [(o.source_uri, o.outcome) for o in out.outcomes] == [
        (ONE, "unchanged"),
        (TWO, "published"),
    ]
    assert [w.source_uri for w in out.written] == [TWO]
    assert effects == [[TWO, ONE]]
    assert len(store.own_retirements) == retired and store.documents[TWO].content == "text of two"


def test_links_that_fail_beside_a_pending_batch_are_answered_once_the_rest_is_written(
    store: _Kept, calls: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the links of an `unchanged` entry, failing beside a batch committed but not
    yet published, leave the batch without its audit row or the labelled entry unwritten,
    which no repeat brings back; when the call answers the refusal, which forbids the repeat
    the links need; or when that repeat does not apply them."""
    asyncio.run(UPSERT(_upsert_body("text of one")))
    monkeypatch.setattr(kh, "handle_knowledge_bulk_add", BULK_ADD)
    insert, down, linked = documents_repo.insert_many, [True], []

    async def unpublished(rows: list[Any], **kw: Any) -> int:
        await insert(rows, **kw)
        raise PublicationPending

    async def after(ctxs: Any) -> list[AnchorOutcome]:
        if down:
            raise errors.BackendUnavailableError("links down")
        linked.extend(c.source_uri for c in ctxs)
        return [AnchorOutcome() for _ in ctxs]

    monkeypatch.setattr(documents_repo, "insert_many", unpublished)
    monkeypatch.setattr(kh.document_effects, "after_publish_many", after)
    entries = [
        _entry(ONE, "text of one", derived_from=[]),
        _entry(TWO, "text of two", derived_from=[]),
        _entry("doc://made-up/three", "text of three", labels=["b"]),
    ]
    body = KnowledgeBulkAddInput(org="org-a", namespace="a", replace=True, entries=entries)
    with pytest.raises(errors.BackendUnavailableError, match="links down"):
        asyncio.run(kh.handle_knowledge_bulk_add_op(body))
    assert [r["subject"]["source_uris"] for r in calls.audited if "count" in r["subject"]] == [
        [TWO]
    ]
    assert [uri for _, uri in calls.alone] == ["doc://made-up/three"]
    down.clear()
    out = asyncio.run(kh.handle_knowledge_bulk_add_op(body))
    assert [o.outcome for o in out.outcomes[:2]] == ["unchanged", "unchanged"]
    assert linked == [ONE, TWO]
