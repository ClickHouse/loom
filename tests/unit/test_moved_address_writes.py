# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""A labelled write over a document of a namespace stores it in the derived shadow and
leaves a tombstone under the namespace that carries no label, which the live row it moved
into the shadow outranks (`documents.moved_away`). For a caller who does not read that
row's label set, `knowledge.delete`, `knowledge.bulk_delete`, `knowledge.upsert` and
`knowledge.bulk_add` at such an address answer, refuse, count and store what they do at an
address that never held a document, and a caller who reads the set is answered as before.
Each case runs the same call in the two worlds.

The delete's harness is `test_hidden_rows_private`'s, inside an HTTP request whose bag
counts its statements: the documents live in a dict read through `documents.get_one`, each
statement the fakes take noted with whether the request counted it, the label reads of the
address under either name among them. The delete's own steps over a deleted document or
none run as written; a live document's removal is the world's. The bulk delete's is
`test_bulk_document_writes_labelled`'s shelf, inside an HTTP request, which logs the kind
of each statement the request sends and the commits of its private work apart. The writes'
harness is `test_hidden_head_write_work`'s: the documents and chunks in memory, each
statement counted at the client seam."""

from __future__ import annotations

import logging
import re
from typing import Any

import pytest

from server.core.errors import LegalHoldError
from server.knowledge.store import datasets as datasets_repo
from tests.unit import test_label_one_document as docs
from tests.unit.source_claims_fake import claims  # noqa: F401 — the module's source claims
from tests.unit.test_bulk_document_writes_labelled import Shelf, shelf  # noqa: F401 — fixture
from tests.unit.test_hidden_removals_private import _call, _org_labelled, _Running, _same_request
from tests.unit.test_hidden_rows_private import (
    _delete_noting_labels,
    _noted_documents,
    _versioned_chunks,
)
from tests.unit.test_label_one_document import world  # noqa: F401 — fixture

# ------------------------------------------------------------------------ knowledge.delete


def _moved(world: Any, *tags: str) -> Any:
    """A labelled write over the namespace's live document: stored in the shadow under the
    set the caller does not read (`docs.LABELLED`), its tombstone under the namespace
    carrying no label. Returns the tombstone."""
    tombstone = docs._doc(docs.NS, 1, *tags).model_copy(update={"superseded_at": docs.SET_AT})
    world.put(tombstone)
    world.put(docs._doc(docs.SHADOW, 2, *tags))
    return tombstone


def _delete_steps(monkeypatch: pytest.MonkeyPatch, running: _Running) -> None:
    """The delete's own steps over a deleted document or none as written, the pending
    governance record and the forgetting of the datasets noted; a live document's removal
    stays the world's."""
    from server.core import governance_journal

    world_found = docs.writes._delete_found

    async def found(input: Any, namespace: str, doc: Any, *a: Any, **kw: Any) -> Any:
        running.note(f"tombstone {namespace}")
        live = doc is not None and doc.superseded_at is None
        return await (world_found if live else docs._DELETE_FOUND)(input, namespace, doc, *a, **kw)

    async def record_pending() -> None:
        running.note("record")

    async def forget_published(org: str, namespace: str, through: dict[str, int]) -> None:
        running.note(f"forget {namespace}")

    monkeypatch.setattr(docs.writes, "_delete_found", found)
    monkeypatch.setattr(governance_journal, "record_pending", record_pending)
    monkeypatch.setattr(datasets_repo, "forget_published", forget_published)


def _delete_world(
    world: Any, monkeypatch: pytest.MonkeyPatch, *, served: bool
) -> tuple[_Running, dict[str, dict[int, int]]]:
    """The delete's world in an org that may hold labelled rows, its caller reading the
    shadow's set when `served`; the chunks it holds by namespace and version."""
    docs._scope(monkeypatch, served=served)
    _org_labelled(monkeypatch, True)
    running = _Running()
    _noted_documents(world, monkeypatch, running, authority="clickhouse")
    held: dict[str, dict[int, int]] = {}
    _versioned_chunks(monkeypatch, running, held)
    _delete_steps(monkeypatch, running)
    return running, held


@pytest.mark.parametrize("leftovers", [0, 2], ids=["no chunks", "chunks below the tombstone"])
async def test_a_delete_at_a_moved_address_counts_as_one_at_an_empty_address(
    world: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, leftovers: int
) -> None:
    """Fails when knowledge.delete, at an address whose document a labelled write moved into
    the derived shadow under a set its caller does not read, runs as over a deleted
    document: it files a governance removal under its caller, forgets the version's
    datasets, retires the chunks left below the tombstone and answers `deleted: true` with
    their count. Fails too when it answers, counts, notes or holds its store figures back
    otherwise than the same delete at an address that never held a document. The moved
    document is removed as private work once the delete's own steps answered, as a hidden
    document is (`_remove_hidden`); the tombstone and the chunks below it stay."""
    caplog.set_level(logging.WARNING)
    running, held = _delete_world(world, monkeypatch, served=False)
    tombstone = _moved(world)
    held[docs.NS] = {1: leftovers}
    moved = await _call(running, _delete_noting_labels, caplog)
    assert (world.live, held) == ({docs.NS: tombstone}, {docs.NS: {1: leftovers}})
    went = ("record", "forget", "retire", "leftovers")
    assert [what for what, _ in moved.sent if what.split()[0] in went] == []
    world.live.clear()
    held.clear()
    none = await _call(running, _delete_noting_labels, caplog)
    assert moved.answer == none.answer
    assert none.answer[0]["outcome"] == "unchanged"
    _same_request(moved, none)
    assert moved.withheld


async def test_a_delete_at_a_moved_address_by_a_reader_of_the_set_deletes_the_document(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a caller who reads the set the labelled write stored the document under
    is not served that document at the moved address: its delete acts on the shadow's
    document, and the namespace's tombstone stays as it is."""
    running, _ = _delete_world(world, monkeypatch, served=True)
    tombstone = _moved(world)
    out = await docs._delete()
    assert (out.deleted, out.outcome) == (True, "deleted")
    assert world.live == {docs.NS: tombstone}
    assert f"tombstone {docs.SHADOW}" in [what for what, _ in running.world.sent]


async def test_a_held_source_of_a_moved_document_refuses_no_delete_its_caller_is_not_served(
    world: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the legal hold check before the delete's claim judges the tombstone a
    labelled write left under the namespace by its removal entries alone: a hold on the
    source it carries refuses the delete 423, which no delete at an address that never
    held a document is, and which tells the caller the address holds a held document. The
    moved document is kept by the hold, and its removal's failure is logged from no
    request. A caller who reads the set is refused."""
    caplog.set_level(logging.WARNING)
    running, _ = _delete_world(world, monkeypatch, served=False)
    docs._held(monkeypatch, world, "wiki")
    _moved(world, "source:wiki")
    moved = await _call(running, _delete_noting_labels, caplog)
    assert sorted(world.live) == [docs.NS, docs.SHADOW]
    world.live.clear()
    none = await _call(running, _delete_noting_labels, caplog)
    assert moved.answer == none.answer
    _same_request(moved, none)
    docs._scope(monkeypatch, served=True)
    _moved(world, "source:wiki")
    with pytest.raises(LegalHoldError):
        await docs._delete()
    assert sorted(world.live) == [docs.NS, docs.SHADOW]


# ------------------------------------------------------------------- knowledge.bulk_delete


def _bulk_moved(shelf: Shelf, label_set: int, leftovers: int = 0) -> tuple[Any, Any]:
    """A labelled write over the namespace's document at the bulk harness's address: stored
    in the shadow under `label_set`, its tombstone under the namespace carrying no label,
    `leftovers` chunks below it. Returns the tombstone and the moved document."""
    from tests.unit import test_bulk_document_writes_labelled as bulk

    tombstone = bulk._doc(bulk.NS, bulk.URI).model_copy(update={"superseded_at": bulk.SET_AT})
    moved = bulk._doc(bulk.SHADOW, bulk.URI, label_set=label_set).model_copy(update={"version": 6})
    shelf.put(tombstone, chunks=leftovers)
    shelf.put(moved)
    return tombstone, moved


@pytest.mark.parametrize("leftovers", [0, 2], ids=["no chunks", "chunks below the tombstone"])
@pytest.mark.parametrize("reads_shadow", [False, True], ids=["reads no shadow set", "reads one"])
def test_a_bulk_delete_at_a_moved_address_sends_and_answers_as_at_an_empty_address(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch, leftovers: int, reads_shadow: bool
) -> None:
    """Fails when knowledge.bulk_delete, at an address whose document a labelled write
    moved into the derived shadow under a set its caller does not read, deletes the
    tombstone that write left again: it retires the chunks left below it, answers their
    count and names its version to the dataset sweep. Fails too when the answer, the chunk
    counts and retirements, the head checks, the label reads of the address, the hold
    checks, the sweep, the commits or the effects the request sends differ from the same
    call's at an address that never held a document, whether or not the caller reads
    another set of the shadow. The tombstone and the chunks below it stay, and the moved
    document goes after the call's pass as private work, as `knowledge.delete` removes
    it."""
    from tests.unit import test_bulk_document_writes_labelled as bulk

    bulk._lacks_the_removal(monkeypatch, shadow_served=reads_shadow)
    _org_labelled(monkeypatch, True)
    sent: dict[str, list[Any]] = {
        "counted": shelf.counted,
        "retired": shelf.retired,
        "heads_read": shelf.heads_read,
        "labels_read": shelf.labels_read,
        "checked": shelf.checked,
        "forgotten": shelf.forgotten,
        "inserted": shelf.inserted,
        "effects": shelf.effects,
    }

    def call() -> dict[str, Any]:
        shelf.put(bulk._doc(bulk.NS, bulk.OTHER), chunks=3)
        seen: dict[str, Any] = {"answer": bulk._answered(bulk.URI, bulk.OTHER).model_dump()}
        for name, log in sent.items():
            seen[name] = list(log)
            log.clear()
        return seen

    empty = call()
    tombstone, _ = _bulk_moved(shelf, bulk.UNREAD, leftovers)
    assert call() == empty
    assert [uris for _, uris in empty["labels_read"]] == [(bulk.URI,)] * 2
    at = (bulk.NS, bulk.URI), (bulk.SHADOW, bulk.URI)
    assert shelf.rows[at[0]] == tombstone and shelf.chunks[at[0]] == leftovers
    assert not shelf.live(*at[1]) and shelf.apart == [bulk.SHADOW]


def test_a_bulk_delete_at_a_moved_address_by_a_reader_of_the_set_deletes_the_document(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a caller who reads the set the labelled write stored the document under
    is not served it at the moved address: its bulk delete deletes the shadow's document
    with its chunks, and the namespace's tombstone stays as it is."""
    from tests.unit import test_bulk_document_writes_labelled as bulk

    bulk._lacks_the_removal(monkeypatch, shadow_served=True)
    _org_labelled(monkeypatch, True)
    tombstone, _ = _bulk_moved(shelf, bulk.LABELLED)
    shelf.chunks[(bulk.SHADOW, bulk.URI)] = 2
    out = bulk._bulk_delete(bulk.URI)
    assert bulk._counts(out) == {bulk.URI: 2}
    assert not shelf.live(bulk.SHADOW, bulk.URI)
    assert shelf.rows[(bulk.NS, bulk.URI)] == tombstone


# ------------------------------------------------------------------------ knowledge.upsert

_LABEL_READ = re.compile(
    r"FROM loom\.documents FINAL\s+WHERE org = \{org:String\} AND namespace = \{ns:String\}"
    r" AND source_uri IN \{uris:Array\(String\)\}\s*$"
)


def _label_rows(seam: Any, names: dict[str, dict[str, Any]]) -> None:
    """The label reads of an address under either name (`documents._read` with columns, a
    deleted row included), answered at the seam from the rows each name holds."""

    def rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        held = names.get(params["ns"], {})
        return [held[u].model_dump() for u in params["uris"] if u in held]

    seam.on(_LABEL_READ, rows)


def _moved_rows(names: dict[str, dict[str, Any]], *tags: str) -> tuple[Any, Any]:
    """A labelled write over the namespace's document at the address, which carried an
    original anyone's write keeps and `tags`: stored in the shadow under a set the writer
    does not read, its tombstone under the namespace carrying no label. Returns the
    tombstone and the moved document."""
    from tests.unit.test_hidden_head_write_work import HIDDEN, NS, SHADOW, _doc, _theirs
    from tests.unit.test_link_effects import AT

    original = {
        "user_id": "-",
        "blob_path": "blobs/theirs.pdf",
        "blob_size": 10,
        "blob_content_type": "application/pdf",
        "original_filename": "theirs.pdf",
        "tags": list(tags),
    }
    names[NS][HIDDEN[1]] = _doc(HIDDEN[1], revision=2, superseded_at=AT, **original)
    names[SHADOW][HIDDEN[1]] = _theirs(version=11, revision=3, **original)
    return names[NS][HIDDEN[1]], names[SHADOW][HIDDEN[1]]


def _holds_read(monkeypatch: pytest.MonkeyPatch, *, held: bool) -> list[str]:
    """Each read of the target's held set, by the target read. When `held`, a hold of
    source `wiki` covers the documents that carry its tag, as
    `test_label_one_document._held_since` places it: the held set covers them, and the
    check of a write over a document its caller is served refuses 423 one that drops the
    tag (`legal_holds.assert_tags_kept`). The target's own holds otherwise."""
    from server.knowledge.app import writes
    from server.knowledge.domain.legal_holds import HeldSet, source_names_of

    real, reads = writes.legal_holds.held_set, []

    async def held_set(org: str, target: str) -> Any:
        reads.append(target)
        return HeldSet({"wiki": (1,)}, {}) if held else await real(org, target)

    async def assert_tags_kept(org: str, namespace: str, kept: Any, **_: Any) -> None:
        for prior, tags in kept.values():
            if prior is not None and "wiki" in source_names_of(prior.tags) - source_names_of(tags):
                raise LegalHoldError("held", namespace=namespace)

    monkeypatch.setattr(writes.legal_holds, "held_set", held_set)
    if held:
        monkeypatch.setattr(writes.legal_holds, "assert_tags_kept", assert_tags_kept)
    return reads


def _stored(row: Any) -> dict[str, Any]:
    from tests.unit.test_hidden_head_write_work import _HISTORY

    return row.model_dump(exclude=_HISTORY)


async def _bulk_add_op(uri: str = "") -> Any:
    """A `knowledge.bulk_add` of one entry in the namespace, as a caller sends it, at `uri`
    or the moved document's address."""
    from server.knowledge.api.models_knowledge import KnowledgeBulkAddInput
    from tests.unit.test_hidden_head_write_work import HIDDEN, MINE, NS, ORG

    entry = {"source_uri": uri or HIDDEN[1], "title": "Mine", "content": MINE}
    return await docs.writes.handle_knowledge_bulk_add_op(
        KnowledgeBulkAddInput(org=ORG, namespace=NS, entries=[entry])
    )


def _answered(out: Any) -> Any:
    """`out` as answered, but for the document id and the revision, which a hidden head's
    revision still numbers (`test_hidden_head_write_work._DIFFER`), at any depth."""
    from tests.unit.test_hidden_head_write_work import _DIFFER

    def drop(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: drop(v) for k, v in value.items() if k not in _DIFFER}
        if isinstance(value, list):
            return [drop(v) for v in value]
        return value

    return drop(out.model_dump())


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize("bulk", [False, True], ids=["upsert", "bulk_add"])
async def test_a_write_at_a_moved_address_answers_and_stores_as_at_an_empty_address(
    monkeypatch: pytest.MonkeyPatch, bulk: bool
) -> None:
    """Fails when a `knowledge.upsert`, or a `knowledge.bulk_add` entry, stored in the
    namespace, at an address whose document a labelled write moved into the derived shadow
    under a set its writer does not read, decides over the tombstone that write left there
    as over a deleted document it is served: its row carries that document's original, or
    it answers, counts or stores otherwise than the same write at an address that never
    held a document, the reads of the target's holds included, one before the claim and
    one under it. The revision still numbers past the tombstone, as past any hidden head.
    The moved document goes as private work under an upsert, as a hidden document under
    the other name does, and stays under a bulk write, which reads the namespace alone."""
    from tests.unit.test_hidden_head_write_work import (
        HIDDEN,
        NS,
        PLAIN,
        SHADOW,
        _counted,
        _emptied,
        _op_world,
        _sent,
        _upsert_op,
    )

    op = _bulk_add_op if bulk else _upsert_op
    store, seam, names = await _op_world(monkeypatch, PLAIN, op)
    _org_labelled(monkeypatch, True)
    _label_rows(seam, names)
    reads = _holds_read(monkeypatch, held=False)
    _moved_rows(names)
    out, over_moved = await _sent(seam, op)
    mine, shadowed = names[NS][HIDDEN[1]], names[SHADOW][HIDDEN[1]]
    assert (shadowed.superseded_at is None, mine.revision) == (bulk, 3)
    read_over_moved = list(reads)
    _emptied(store, seam, names)
    reads.clear()
    first, at_empty = await _sent(seam, op)
    assert _counted(over_moved) == _counted(at_empty)
    # The target's holds: once before the claim and once under it, whatever the address holds.
    assert read_over_moved == reads == [NS, NS]
    assert _answered(out) == _answered(first)
    assert _stored(mine) == _stored(names[NS][HIDDEN[1]])


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects would run
@pytest.mark.parametrize("bulk", [False, True], ids=["upsert", "bulk_add"])
async def test_a_write_at_a_moved_address_whose_held_source_it_drops_is_refused_as_alone(
    monkeypatch: pytest.MonkeyPatch, bulk: bool
) -> None:
    """The tombstone a labelled write left carries the tag of source `wiki`, which the moved
    document no longer carries, and a hold of that source placed since covers it; the
    write drops the tag. Fails when the write, or a `knowledge.bulk_add` entry there, is
    written or refused otherwise than 422 `row_key_held`, which names no hold, as over any
    head its writer is not served whose held source it drops; the entry answers that
    refusal alone. Fails too when the batch reads the target's holds only where an address
    holds a row: at an address that never held a document it reads them as a single write
    does, so whether it reads them tells nothing of the rows. The tombstone and the moved
    document stay."""
    from server.core.errors import ValidationError
    from tests.unit.test_hidden_head_write_work import (
        HIDDEN,
        NS,
        PLAIN,
        SHADOW,
        _emptied,
        _op_world,
        _sent,
        _upsert_op,
    )

    op = _bulk_add_op if bulk else _upsert_op
    store, seam, names = await _op_world(monkeypatch, PLAIN, op)
    _org_labelled(monkeypatch, True)
    _label_rows(seam, names)
    reads = _holds_read(monkeypatch, held=True)
    tombstone, moved = _moved_rows(names, "source:wiki")
    moved = names[SHADOW][HIDDEN[1]] = moved.model_copy(update={"tags": []})
    if bulk:
        out, _ = await _sent(seam, op)
        assert [(o.outcome, o.written, o.refused and o.refused.reason) for o in out.outcomes] == [
            ("refused", False, "row_key_held")
        ]
    else:
        with pytest.raises(ValidationError) as refused:
            await _sent(seam, op)
        assert refused.value.extra == {"reason": "row_key_held"}
    assert (names[NS][HIDDEN[1]], names[SHADOW][HIDDEN[1]]) == (tombstone, moved)
    _emptied(store, seam, names)
    reads.clear()
    await _sent(seam, op)
    assert reads and names[NS][HIDDEN[1]].superseded_at is None
