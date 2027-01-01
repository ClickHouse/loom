"""A write that leaves a live document's text and file as they were stores the document's
`ingested_at`, the time that text was written, on the document row and on every chunk
row it writes, beside the author it keeps. Every other write stores its own time: new
text, a new original, a write over a deleted document or at a new address, and a draft's
publish, whose time is the time of its publisher's name. Such a write stores the
stricter of the class it declares and the document's when either is a copied class, and
an internal rewrite that keeps the text the class the document holds, on those rows; a
labelled write stored under the other name of its address than a live document that
holds its text stores at least that document's copied class."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import ops
from server.core import label_scope, naming
from server.knowledge.api.models_knowledge import (
    KnowledgeAddInput,
    KnowledgeBulkAddInput,
    KnowledgeUpsertInput,
)
from server.knowledge.app import copy_rewrite, speaker_documents
from server.knowledge.app import writes as kh
from server.knowledge.domain import access_list
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.sources import json_object
from server.knowledge.domain.speaker_text import SPEAKER_ERASURE_ACTOR
from server.knowledge.store.documents import DocumentRow
from server.memory.app import labels as write_labels
from server.memory.domain.labels import LabelSet, Pair
from tests.unit.test_knowledge_delete_looks_again import URI, _add, _upsert
from tests.unit.test_knowledge_write_claims import _Claimed, _metadata

pytestmark = pytest.mark.overtaken_check

TEXT = "first text"
WRITTEN = datetime(2026, 1, 1)
# The document's writer, another than the caller of every write below.
THEIRS = {
    "agent": "-",
    "user_id": "bob",
    "session_id": "-",
    "actor": "human:bob@example.com",
    "source_class": "asserted",
}
# The label of a write that names no namespace and no person.
PLAIN = LabelSet((), (), "bot", "service_account")
# The columns of `THEIRS` a chunk row holds.
_CHUNK_AUTHOR = ("agent", "user_id", "session_id", "source_class")


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _aged(monkeypatch: pytest.MonkeyPatch, text: str = TEXT) -> _Claimed:
    """A stored document whose row and chunk rows say `THEIRS` wrote `text` at `WRITTEN`."""
    store = _Claimed(monkeypatch)
    asyncio.run(_upsert(text))
    store.documents[URI] = store.documents[URI].model_copy(
        update={"ingested_at": WRITTEN, **THEIRS}
    )
    for chunk in store.chunks:
        chunk.update(
            ingested_at=WRITTEN, created_at=WRITTEN, **{c: THEIRS[c] for c in _CHUNK_AUTHOR}
        )
    return store


def _chunks_of(store: _Claimed, version: int) -> list[dict[str, Any]]:
    return [c for c in store.chunks if c["source_uri"] == URI and c["doc_version"] == version]


def _author_of(row: DocumentRow) -> dict[str, str]:
    return {c: str(getattr(row, c)) for c in kh._AUTHOR_COLUMNS}


async def _bulk_entry(store: _Claimed) -> Any:
    entry = {"source_uri": URI, "content": TEXT, "title": "T"}
    return await kh.handle_knowledge_bulk_add(
        KnowledgeBulkAddInput(org="o", namespace="n", entries=[entry])
    )


async def _rechunk(store: _Claimed) -> Any:
    """The write `loom rechunk` sends for a document whose cut changed."""
    row = store.documents[URI]
    return await kh.handle_knowledge_upsert(
        ops._rewrite_body(row),
        read_version=row.version,
        permissions=access_list.from_json(row.access_json),
        review_route="internal:rechunk",
        embed_path="rechunk",
        rewrite=True,
    )


async def _speaker_rewrite(store: _Claimed) -> Any:
    """A speaker erasure's rewrite whose plan removes no turn: the head's own text."""
    row = store.documents[URI]
    return await speaker_documents.store_revision(
        row, row.content, review_route="internal:erasure", writer=SPEAKER_ERASURE_ACTOR
    )


SAME_TEXT: dict[str, Callable[[_Claimed], Awaitable[Any]]] = {
    "upsert": lambda store: _upsert(TEXT),
    "add": lambda store: _add(TEXT),
    "bulk_add": _bulk_entry,
    "reindex": lambda store: _metadata(reindex=True),
    "rechunk": _rechunk,
    "speaker_rewrite": _speaker_rewrite,
}


@pytest.mark.parametrize("path", list(SAME_TEXT))
def test_a_write_that_keeps_the_text_keeps_the_time_of_the_text(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Fails when a write path that stores a live document's own text again stores the
    time of that write as the text's, on the row or on a chunk row: the row would keep its
    author and read as written after everything that happened since the text was."""
    store = _aged(monkeypatch)
    before, started = store.documents[URI], _now()
    asyncio.run(SAME_TEXT[path](store))
    stored = store.documents[URI]
    assert _author_of(stored) == THEIRS
    assert stored.revision == 2 and stored.version > before.version
    assert stored.content == TEXT and stored.ingested_at == WRITTEN
    chunks = _chunks_of(store, stored.version)
    assert chunks, "the write stores its text's chunks again"
    assert {c["ingested_at"] for c in chunks} == {WRITTEN}
    # When the chunk rows were stored: the chunk TTL and partition count from the write.
    assert all(c["created_at"] >= started for c in chunks)
    assert all(
        {k: c[k] for k in _CHUNK_AUTHOR} == {k: THEIRS[k] for k in _CHUNK_AUTHOR} for c in chunks
    )


MOVED_WRITES: dict[str, Callable[[str], Awaitable[Any]]] = {
    "upsert": _upsert,
    "add": _add,
    "bulk_add": lambda text: kh.handle_knowledge_bulk_add(
        KnowledgeBulkAddInput(
            org="o", namespace="n", entries=[{"source_uri": URI, "content": text, "title": "T"}]
        )
    ),
}


def _moves_while_embedding(
    store: _Claimed, monkeypatch: pytest.MonkeyPatch, text: str, at: datetime
) -> None:
    """Another writer's row with `text`, written at `at`, lands at the address once the
    next write has read it and before that write's claim."""
    embed_many = store.embedder.embed_many
    landed: list[int] = []

    async def another_write_lands(texts: list[str]) -> list[list[float]]:
        if not landed:
            held = store.documents[URI]
            moved = {
                "version": held.version + 100,
                "revision": 2,
                "content": text,
                "ingested_at": at,
                **THEIRS,
            }
            store.documents[URI] = held.model_copy(update=moved)
            landed.append(held.version + 100)
        return await embed_many(texts)

    monkeypatch.setattr(store.embedder, "embed_many", another_write_lands)


@pytest.mark.parametrize("path", list(MOVED_WRITES))
def test_a_write_over_a_head_that_moved_takes_the_time_of_the_head_it_lands_on(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Fails when a write keeps the time its plan read before the claim, or its own: the
    head it lands on holds the text it sends, written by another writer at another time,
    and the plan made under the claim keeps that writer and that time."""
    store = _Claimed(monkeypatch)
    asyncio.run(_upsert(TEXT))
    _moves_while_embedding(store, monkeypatch, "second text", WRITTEN)
    asyncio.run(MOVED_WRITES[path]("second text"))
    stored = store.documents[URI]
    assert stored.revision == 3 and stored.content == "second text"
    assert _author_of(stored) == THEIRS and stored.ingested_at == WRITTEN
    chunks = _chunks_of(store, stored.version)
    assert chunks and {c["ingested_at"] for c in chunks} == {WRITTEN}


@pytest.mark.parametrize("path", list(MOVED_WRITES))
def test_a_same_text_write_over_a_head_that_moved_to_other_text_takes_its_own_time(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Fails when a write keeps the time of the head it read before the claim over a head
    that holds other text by then: what it stores there is new text, the writer's."""
    store = _aged(monkeypatch)
    _moves_while_embedding(store, monkeypatch, "their later text", WRITTEN)
    started = _now()
    asyncio.run(MOVED_WRITES[path](TEXT))
    stored = store.documents[URI]
    assert stored.revision == 3 and stored.content == TEXT
    assert _author_of(stored) != THEIRS and stored.ingested_at >= started
    chunks = _chunks_of(store, stored.version)
    assert chunks and all(c["ingested_at"] >= started for c in chunks)


def _stamp() -> dict[str, str]:
    """The writer of the rows `_built` builds: another than `THEIRS`."""
    return {
        "agent": "-",
        "user_id": "alice",
        "session_id": "-",
        "actor": "human:alice@example.com",
        "source_class": "asserted",
    }


def _original(sha: str) -> kh._Fresh:
    """The original a write brings, as its plan takes it: one whose SHA-256 is `sha`, the
    only field the plan reads here."""
    return kh._Fresh(sha=sha, size=1, content_type="", filename="", b64="")


def _built(
    head: DocumentRow | None, plan: kh._Plan, now: datetime, *, published_by: str = ""
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The row and the one chunk row `_version_rows` builds for a write of `TEXT` over
    `head` at `now`."""
    body = KnowledgeAddInput(org="o", namespace="n", source_uri=URI, content=TEXT, title="T")
    row, chunks = kh._version_rows(
        "o",
        "n",
        body,
        kh._Embedded([Chunk(idx=0, text=TEXT)], [[0.0, 0.0, 1.0]]),
        prior=head,
        plan=plan,
        version=(head.version if head is not None else 0) + 1,
        original=("", 0, "", ""),
        embedder=SimpleNamespace(model_name="fake", dim=3),  # type: ignore[arg-type]
        now=now,
        published_by=published_by,
    )
    return dict(row), [dict(c) for c in chunks]


def test_a_write_that_changes_the_text_or_the_file_takes_its_own_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a write that stores new text, a new original, a text over a deleted
    document or a document at a new address keeps an earlier time: the row is its
    writer's, and would read as written before the writer wrote it."""
    store = _aged(monkeypatch)
    started = _now()
    asyncio.run(_upsert("second text"))
    stored = store.documents[URI]
    assert stored.revision == 2 and _author_of(stored) != THEIRS
    assert stored.ingested_at >= started
    assert all(c["ingested_at"] >= started for c in _chunks_of(store, stored.version))

    head = _aged(monkeypatch).documents[URI]
    body = KnowledgeAddInput(org="o", namespace="n", source_uri=URI, content=TEXT, title="T")
    now = datetime(2026, 2, 1)
    # The same text with another original: its uploader is the author, at the write's time.
    plan = kh._plan(head, body, _stamp(), _original("other-sha"))
    row, chunks = _built(head, plan, now)
    assert plan.written_at is None and row["user_id"] == "alice"
    assert row["ingested_at"] == now and [c["ingested_at"] for c in chunks] == [now]
    # The same text over a deleted document, and at an address that holds none.
    gone = head.model_copy(update={"superseded_at": datetime(2026, 1, 2)})
    for over in (gone, None):
        plan = kh._plan(over, body, _stamp())
        row, chunks = _built(over, plan, now)
        assert plan.written_at is None and row["user_id"] == "alice"
        assert row["ingested_at"] == now and [c["ingested_at"] for c in chunks] == [now]
    # The control: the same text over the live document keeps its time.
    kept = kh._plan(head, body, _stamp())
    row, chunks = _built(head, kept, now)
    assert kept.written_at == WRITTEN and row["user_id"] == "bob"
    assert row["ingested_at"] == WRITTEN
    assert [(c["ingested_at"], c["created_at"]) for c in chunks] == [(WRITTEN, now)]
    # A head that holds an original: the same text with that original, or with none,
    # keeps the time, and with another original takes the write's.
    filed = head.model_copy(update={"blob_path": "sha-1"})
    assert kh._plan(filed, body, _stamp(), _original("sha-1")).written_at == WRITTEN
    assert kh._plan(filed, body, _stamp()).written_at == WRITTEN
    assert kh._plan(filed, body, _stamp(), _original("sha-2")).written_at is None
    # An internal rewrite (keep_kind) to other text takes its own time.
    other = body.model_copy(update={"content": "other"})
    rewritten = kh._plan(head, other, _stamp(), keep_kind=True)
    row, chunks = _built(head, rewritten, now)
    assert rewritten.written_at is None
    assert row["ingested_at"] == now and [c["ingested_at"] for c in chunks] == [now]


def test_a_publish_that_keeps_the_text_takes_the_time_of_the_publish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a draft's publish over the text the document holds keeps the text's
    time: the row names its publisher at `ingested_at`, so a name set now would read as
    set when the text was written."""
    head = _aged(monkeypatch).documents[URI]
    body = KnowledgeAddInput(org="o", namespace="n", source_uri=URI, content=TEXT, title="T")
    plan = kh._plan(head, body, _stamp())
    assert plan.written_at == WRITTEN  # the plan of a write that keeps the text
    now = datetime(2026, 2, 1)
    row, chunks = _built(head, plan, now, published_by="human:carol@example.com")
    assert row["published_by"] == "human:carol@example.com" and row["user_id"] == "bob"
    assert row["ingested_at"] == now
    assert [(c["ingested_at"], c["created_at"]) for c in chunks] == [(now, now)]


COPIED_WRITES: dict[str, Callable[[str], Awaitable[Any]]] = {
    "upsert": lambda declared: kh.handle_knowledge_upsert(
        KnowledgeUpsertInput(
            org="o", namespace="n", source_uri=URI, content=TEXT, title="T", source_class=declared
        )
    ),
    "add": lambda declared: kh.handle_knowledge_add(
        KnowledgeAddInput(
            org="o", namespace="n", source_uri=URI, content=TEXT, title="T", source_class=declared
        )
    ),
    "bulk_add": lambda declared: kh.handle_knowledge_bulk_add(
        KnowledgeBulkAddInput(
            org="o",
            namespace="n",
            source_class=declared,
            entries=[{"source_uri": URI, "content": TEXT, "title": "T"}],
        )
    ),
    "guarded_upsert": lambda declared: kh.handle_knowledge_upsert(
        KnowledgeUpsertInput(
            org="o",
            namespace="n",
            source_uri=URI,
            content=TEXT,
            title="T",
            source_class=declared,
            expected_revision=1,
        )
    ),
    "replacing_load": lambda declared: kh.handle_knowledge_bulk_add(
        KnowledgeBulkAddInput(
            org="o",
            namespace="n",
            source_class=declared,
            replace=True,
            entries=[{"source_uri": URI, "content": TEXT, "title": "T"}],
        )
    ),
}
# The writes that store nothing when the document already holds what they send.
SETTLING = ("guarded_upsert", "replacing_load")


@pytest.mark.parametrize("declared", ["imported", "external"])
@pytest.mark.parametrize("path", list(COPIED_WRITES))
def test_a_write_that_keeps_the_text_and_declares_it_copied_stores_that_class(
    monkeypatch: pytest.MonkeyPatch, path: str, declared: str
) -> None:
    """Fails when a write that stores a live document's own text again and declares that
    text copied from outside Loom stores the document's class on the row or on a chunk
    row, so a read does not fence the text; when the row is not its writer's, or holds
    another time than its text's; when a guarded write or a replacing load that changes
    nothing but that class settles as unchanged and stores nothing; or when either,
    sent again over the class it stored, writes another revision."""
    store = _aged(monkeypatch)
    asyncio.run(COPIED_WRITES[path](declared))
    stored = store.documents[URI]
    assert _author_of(stored) == {**THEIRS, "source_class": declared}
    assert stored.revision == 2 and stored.ingested_at == WRITTEN
    chunks = _chunks_of(store, stored.version)
    assert chunks, "the write stores its text's chunks again"
    assert all(
        {k: c[k] for k in _CHUNK_AUTHOR}
        == {k: {**THEIRS, "source_class": declared}[k] for k in _CHUNK_AUTHOR}
        for c in chunks
    )
    if path in SETTLING:
        asyncio.run(COPIED_WRITES[path](declared))
        assert store.documents[URI].version == stored.version


def _reclassed(store: _Claimed, held: str) -> DocumentRow:
    """The stored document and its chunk rows, holding the class `held`."""
    store.documents[URI] = store.documents[URI].model_copy(update={"source_class": held})
    for chunk in store.chunks:
        chunk.update(source_class=held)
    return store.documents[URI]


@pytest.mark.parametrize("declared", ["derived", None])
@pytest.mark.parametrize("path", list(COPIED_WRITES))
def test_a_write_that_keeps_copied_text_stores_no_weaker_class(
    monkeypatch: pytest.MonkeyPatch, path: str, declared: str | None
) -> None:
    """Fails when a write that stores a copied document's own text again under a class
    of Loom's own stores that class on the row or on a chunk row, so a read no longer
    fences the text; or when a guarded write or a replacing load, which would store the
    class the document holds, writes another revision."""
    store = _aged(monkeypatch)
    before = _reclassed(store, "imported")
    asyncio.run(COPIED_WRITES[path](declared))  # type: ignore[arg-type]
    stored = store.documents[URI]
    assert _author_of(stored) == {**THEIRS, "source_class": "imported"}
    assert (stored.version == before.version) is (path in SETTLING)
    chunks = _chunks_of(store, stored.version)
    assert chunks and {c["source_class"] for c in chunks} == {"imported"}


@pytest.mark.parametrize(("content", "kept"), [(TEXT, "asserted"), ("second text", "imported")])
def test_a_rewrite_that_keeps_the_text_keeps_the_class_the_document_holds(
    monkeypatch: pytest.MonkeyPatch, content: str, kept: str
) -> None:
    """A key rewrite writes a stored copy again as the sync declares its copies, and its
    stamp declares nothing of the text. Fails when one that keeps the text of a document
    a person wrote stores its stamp's copied class on the row or on a chunk row, or is
    not the row of the text's writer at the text's time; or when one that sends other
    text stores a weaker class than its stamp's."""
    store = _aged(monkeypatch)
    row = store.documents[URI]
    landed = asyncio.run(
        copy_rewrite.rewrite(
            row,
            content=content,
            description=row.description,
            metadata=json_object(row.metadata),
        )
    )
    stored = store.documents[URI]
    assert landed and stored.revision == 2 and stored.content == content
    assert stored.source_class == kept
    assert {c["source_class"] for c in _chunks_of(store, stored.version)} == {kept}
    if content == TEXT:
        assert _author_of(stored) == THEIRS
        assert stored.ingested_at == WRITTEN


def test_a_rechunk_of_a_document_that_stores_no_class_stores_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `loom rechunk` of a document stored before rows held a class stores
    one on the row or on a chunk row: a read names that document's text copied, and a
    rewrite that declares nothing of the text leaves the row as it is stored."""
    store = _aged(monkeypatch)
    _reclassed(store, "")
    asyncio.run(_rechunk(store))
    stored = store.documents[URI]
    assert stored.revision == 2 and stored.content == TEXT
    assert _author_of(stored) == {**THEIRS, "source_class": ""}
    chunks = _chunks_of(store, stored.version)
    assert chunks and {c["source_class"] for c in chunks} == {""}


@pytest.mark.parametrize("held", ["imported", "external"])
@pytest.mark.parametrize("content", [TEXT, "second text"])
def test_a_rewrite_never_stores_copied_text_under_a_weaker_class(
    monkeypatch: pytest.MonkeyPatch, content: str, held: str
) -> None:
    """Fails when an internal rewrite of a document that holds a copied class, stamped
    with a class of Loom's own, stores that class on the row or on a chunk row, whether it
    sends the document's text or other text: a read would no longer fence the text."""
    store = _aged(monkeypatch)
    _reclassed(store, held)
    body = KnowledgeUpsertInput(org="o", namespace="n", source_uri=URI, content=content, title="T")
    asyncio.run(kh.handle_knowledge_upsert(body, rewrite=True))
    stored = store.documents[URI]
    assert stored.revision == 2 and stored.content == content
    assert stored.source_class == held
    chunks = _chunks_of(store, stored.version)
    assert chunks and {c["source_class"] for c in chunks} == {held}


SHADOW = naming.shadow_of("n")
# The label of a write that names a namespace, which stores it in the shadow of `n`.
APART = LabelSet(("src#0",), (), "bot", "service_account")
# The label of a kept write: its writer's own version beside the shared document.
KEPT = LabelSet((label_scope.kept_entry("bot:loader"),), (), "bot", "service_account")


def _under_the_target(store: _Claimed, held: str) -> DocumentRow:
    """The stored document as the live one under the name `n`, of class `held`, taken out
    of the store: the store holds one row an address, so a write stored under the shadow
    name finds no document under its own."""
    store.chunks.clear()
    return store.documents.pop(URI).model_copy(update={"source_class": held})


async def _stored_apart(
    monkeypatch: pytest.MonkeyPatch,
    pair: Pair[DocumentRow],
    text: str,
    declared: str | None,
    label: LabelSet = APART,
) -> Any:
    """`knowledge.upsert` of `text` into `n` under `label`, over the address's documents
    `pair`, from the step that readies the labelled write to its audit row."""

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(kh.audit, "emit_unawaited", nothing)
    monkeypatch.setattr(write_labels, "record_write", nothing)
    monkeypatch.setattr(kh.label_scope, "scope", nothing)
    monkeypatch.setattr(kh, "_supersede_other_name", nothing)
    body = KnowledgeUpsertInput(
        org="o", namespace="n", source_uri=URI, content=text, title="T", source_class=declared
    )
    op = SimpleNamespace(name="knowledge.upsert")
    ctx = write_labels.WriteContext("o", "n", op, None, None, "")  # type: ignore[arg-type]
    w = await kh._labelled(ctx, body, label, pair)
    return await kh._write_labelled("knowledge.upsert", w, duplicate_hints=False)


@pytest.mark.parametrize(
    ("held", "declared", "text", "stored_class"),
    [
        ("imported", None, TEXT, "imported"),
        ("external", None, TEXT, "external"),
        ("imported", "external", TEXT, "imported"),
        ("external", "imported", TEXT, "imported"),
        # A document that stores no class is read as copied text and stays as stored,
        # or takes the copied class the write declares.
        ("", None, TEXT, ""),
        ("", "external", TEXT, "external"),
        # Neither class is copied, or the text is the write's own: the write's class.
        ("derived", None, TEXT, "asserted"),
        ("imported", None, "second text", "asserted"),
        ("imported", "derived", "second text", "derived"),
    ],
)
def test_a_write_stored_apart_from_a_document_that_holds_its_text_stores_no_weaker_class(
    monkeypatch: pytest.MonkeyPatch,
    held: str,
    declared: str | None,
    text: str,
    stored_class: str,
) -> None:
    """A write whose label names a namespace is stored in the shadow of its target and
    replaces the live document under the target's name. Fails when one that sends the
    text that document holds as copied stores a weaker class on the row or on a chunk
    row, so the text is no longer fenced under the address; or when one of other text,
    or over text written in Loom, stores another class than its own."""
    store = _aged(monkeypatch)
    other = _under_the_target(store, held)
    pair = Pair(served=other, hidden=(), live=(other,))
    out = asyncio.run(_stored_apart(monkeypatch, pair, text, declared))
    stored = store.documents[URI]
    assert (out.outcome, stored.namespace, stored.content) == ("published", SHADOW, text)
    assert stored.source_class == stored_class
    chunks = _chunks_of(store, stored.version)
    assert chunks and {c["source_class"] for c in chunks} == {stored_class}


@pytest.mark.parametrize(
    ("held", "other_class", "stored_class"),
    [
        # A document that stores no class, under either name, names no copied class.
        ("", "asserted", ""),
        ("", "derived", ""),
        ("", "", ""),
        ("asserted", "", ""),
        ("", "external", "external"),
        ("external", "", "external"),
        ("asserted", "imported", "imported"),
    ],
)
def test_a_document_that_stores_no_class_makes_no_kept_text_imported(
    monkeypatch: pytest.MonkeyPatch, held: str, other_class: str, stored_class: str
) -> None:
    """A write under `n` that keeps the text of its live document and replaces a live
    document of the same text under the shadow name. Fails when a document that stores
    no class makes the row or a chunk row `imported`, a class neither document holds and
    the write does not declare; or when the row stores a weaker class than a copied one
    either document holds."""
    store = _aged(monkeypatch)
    head = _reclassed(store, held)
    other = head.model_copy(update={"namespace": SHADOW, "source_class": other_class})
    pair = Pair(served=head, hidden=(), live=(head, other))
    out = asyncio.run(_stored_apart(monkeypatch, pair, TEXT, None, PLAIN))
    stored = store.documents[URI]
    assert (out.outcome, stored.namespace, stored.content) == ("published", "n", TEXT)
    assert stored.source_class == stored_class
    chunks = _chunks_of(store, stored.version)
    assert chunks and {c["source_class"] for c in chunks} == {stored_class}


@pytest.mark.parametrize("unread", ["kept_document", "kept_write", "not_served"])
def test_a_document_a_labelled_write_does_not_replace_or_read_sets_no_class(
    monkeypatch: pytest.MonkeyPatch, unread: str
) -> None:
    """Fails when a labelled write takes a class from a document under the other name of
    its address that it does not replace, a person's kept document or any document
    beside a kept write, or from one its request is not served, which it decides over as
    over none: the write stores its own class."""
    store = _aged(monkeypatch)
    other = _under_the_target(store, "imported")
    if unread == "kept_document":
        pair = Pair(served=other, hidden=(), live=(other,), kept=other, kept_side=(other,))
    elif unread == "kept_write":
        pair = Pair(served=other, hidden=(), live=(other,), shared=other)
    else:
        pair = Pair(served=None, hidden=(other,), live=(other,))
    label = KEPT if unread == "kept_write" else APART
    asyncio.run(_stored_apart(monkeypatch, pair, TEXT, None, label))
    stored = store.documents[URI]
    assert (stored.namespace, stored.source_class) == (SHADOW, "asserted")
    assert {c["source_class"] for c in _chunks_of(store, stored.version)} == {"asserted"}


def _labelled_upsert(text: str, declared: str | None) -> Awaitable[Any]:
    """`knowledge.upsert` of `text` under the class `declared`, once its label is computed:
    the step that stores the write and leaves its audit row."""
    body = KnowledgeUpsertInput(
        org="o", namespace="n", source_uri=URI, content=text, title="T", source_class=declared
    )
    body._label_columns = write_labels.label_columns(PLAIN)
    return kh._write_labelled(
        "knowledge.upsert", kh._Labelled(body, PLAIN, "n", None), duplicate_hints=False
    )


async def _audited_batch(text: str, declared: str | None) -> Any:
    """`knowledge.bulk_add` of one entry of `text` under the class `declared`, with the
    audit row its batch leaves."""
    batch = KnowledgeBulkAddInput(
        org="o",
        namespace="n",
        source_class=declared,
        entries=[{"source_uri": URI, "content": text, "title": "T"}],
    )
    out = await kh.handle_knowledge_bulk_add(batch)
    await kh._audit_batch(batch, out, [PLAIN])
    return out.outcomes[0]


RECORDED: dict[str, Callable[[str, str | None], Awaitable[Any]]] = {
    "upsert": _labelled_upsert,
    "bulk_add": _audited_batch,
}


@pytest.mark.parametrize("path", list(RECORDED))
def test_a_write_that_stores_only_a_stricter_class_is_recorded_as_new_text_is(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Fails when a write that keeps a live document's text and stores a stricter class
    answers or records another thing than a write of new text does: each publishes the
    document's next revision, answers `published` with `written`, and leaves one audit
    row that names the address and that revision."""
    audited: list[dict[str, Any]] = []

    async def emit(**row: Any) -> None:
        audited.append(row)

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def open_scope(*_: Any, **__: Any) -> label_scope.LabelScope:
        # A scope that read the namespace whole: bulk_add refuses a short one before it writes.
        return label_scope.LabelScope(targets=("n",))

    monkeypatch.setattr(kh.audit, "emit", emit)
    monkeypatch.setattr(kh.audit, "emit_unawaited", emit)
    monkeypatch.setattr(write_labels, "record_write", nothing)
    monkeypatch.setattr(kh, "write_scope", open_scope)
    monkeypatch.setattr(kh.label_scope, "scope", nothing)
    answers = []
    for sent, declared in ((TEXT, "imported"), ("second text", None)):
        store = _aged(monkeypatch)
        out = asyncio.run(RECORDED[path](sent, declared))
        stored = store.documents[URI]
        assert stored.revision == 2 and stored.content == sent
        assert stored.source_class == (declared or "asserted")
        answers.append((out.outcome, out.written, out.revision))
    assert answers == [("published", True, 2)] * 2
    kept, changed = audited
    assert kept == changed
    assert kept["event_type"] == f"knowledge.{path}"
    subject = kept["subject"]
    named = (
        (subject["source_uris"], subject["revisions"])
        if path == "bulk_add"
        else (
            [subject["source_uri"]],
            [subject["revision"]],
        )
    )
    assert named == ([URI], [2])
