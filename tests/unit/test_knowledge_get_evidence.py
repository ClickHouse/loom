"""`knowledge.get` answers the evidence a search hit of the same document carries: when
the item was created at its source, where a source's copy came from and how the
namespace's admin graded that source. Both read them through the same helpers, so the
hit and the read of its document never name different values; a document no source
wrote, and a repository's file, costs no read for them, and a copy's grade reads its live
source's one card. Every read here also holds `synced_from.fill` to the fields of the hit
`of_document` builds that carry the document's values (`_read`)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from server.code.domain.index import repo_documents
from server.core.evidence import SyncedFrom
from server.knowledge.api.models_knowledge import KnowledgeGetInput, _SearchHit
from server.knowledge.app import document_reads, lifecycle, synced_from
from server.knowledge.domain.lifecycle import LifecycleMap
from server.knowledge.domain.sources import REPO_DOCUMENTS_ACTOR
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store.documents import DocumentRow, PageDocument
from server.observability import degradations
from tests.unit.synced_from_world import (
    MIRROR,
    ORG,
    SOURCE_ID,
    VERIFIED,
    WORKER,
    WRITTEN,
    Reads,
    copy_address,
    page_row,
    ranked_chunk,
    search_over,
    sync_state,
    upload_row,
)

# The mirrored source whose copy a read serves in the reader's namespace.
MIRROR_SOURCE = "00000000-0000-0000-0000-00000000000b"

# The fields of the hit `of_document` hands `fill` that hold the document's values; every
# other field of that hit is a placeholder, but for the two `fill` sets.
GIVEN = frozenset({"source_uri", "tags", "namespace", "source_class", "_stored_at"})
SET_BY_FILL = frozenset({"synced_from", "_source_state"})
HIT_FIELDS = frozenset(_SearchHit.model_fields) | frozenset(_SearchHit.__private_attributes__)
fields_read: set[str] = set()


class _Watched(_SearchHit):
    """A search hit that notes in `fields_read` each of its fields read."""

    def __getattribute__(self, name: str) -> Any:
        if name in HIT_FIELDS:
            fields_read.add(name)
        return super().__getattribute__(name)


def _document(page: PageDocument) -> DocumentRow:
    """The whole row `knowledge.get` reads for the live document `page` describes."""
    return DocumentRow(
        org=ORG,
        namespace=page["namespace"],
        source_uri=page["source_uri"],
        doc_id="d-1",
        title=page["title"],
        content="The marrowgate sluice opens two hours before the spring tide.",
        tags=page["tags"],
        metadata=page["metadata"],
        version=page["version"],
        ingested_at=WRITTEN,
        actor=page["actor"],
        source_class=page["source_class"],
        revision=page["revision"],
    )


async def _read(
    row: DocumentRow, *, namespace: str = "", uri: str = "", mirrored: bool = False
) -> Any:
    """The `knowledge.get` answer for the live `row` with its source's evidence filled,
    read in `namespace` (the row's own by default) at `uri` (the row's address by
    default). Fails when `fill` reads a field of the hit `of_document` builds that holds a
    placeholder (`GIVEN`)."""
    uri = uri or row.source_uri
    out = document_reads._get_output(row, uri, namespace=namespace, mirrored=mirrored)
    asked = KnowledgeGetInput(org=ORG, namespace=namespace or row.namespace, source_uri=uri)
    fields_read.clear()
    with patch.object(synced_from, "_SearchHit", _Watched):
        out.synced_from, out.authority = await document_reads._source_evidence(
            asked, row, out.metadata or {}, mirrored=mirrored
        )
    # `fill` reads every hit's class: a read that noted none watched nothing.
    assert "source_class" in fields_read
    placeholders = fields_read - GIVEN - SET_BY_FILL
    assert not placeholders, f"placeholders read: {sorted(placeholders)}"
    return out


def _graded(monkeypatch: pytest.MonkeyPatch, reads: Reads, grade: Any) -> AsyncMock:
    """The source listing `reads` answers and the card grade read answering `grade` (a
    stored grade, None for no card, an exception for a failed read), recorded."""
    monkeypatch.setattr(synced_from.store, "read_states", reads.read_states)
    monkeypatch.setattr(synced_from.coverage_sources, "live_sources", reads.live_sources)
    card = (
        AsyncMock(side_effect=grade)
        if isinstance(grade, Exception)
        else AsyncMock(return_value=grade)
    )
    monkeypatch.setattr(catalog_store, "card_authority", card)
    return card


@pytest.mark.parametrize(
    ("stored", "served"),
    [
        ("2030-03-04T05:06:07Z", "2030-03-04T05:06:07+00:00"),
        ("2030-03-04T07:06:07+02:00", "2030-03-04T05:06:07+00:00"),
        ("1970-01-01T00:00:00Z", None),
        ("not a time", None),
        (None, None),
    ],
)
def test_created_at_is_the_source_s_creation_time_in_utc(stored: str | None, served: str) -> None:
    """Fails when `created_at` is not the time the document's metadata records under
    `source_created_at` in UTC, or serves a time before 1971 or a text that is no time."""
    metadata = {} if stored is None else {"source_created_at": stored}
    row = _document(page_row("team", "docs/rota.md", "Rota", metadata, actor="user:alice"))
    assert document_reads._get_output(row, row.source_uri).created_at == served


async def test_a_copy_names_the_origin_and_grade_its_search_hit_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the read of a worker's copy names another origin, kind, host id, time or
    uploader than a search hit of it, another grade than the one the admin gave its live
    source, or reads any card but that source's."""
    page = upload_row("team", "page-1")
    reads = Reads(
        [page],
        {"team": {"notes": sync_state(verified_at=VERIFIED)}},
        {("team", "notes"): SOURCE_ID},
    )
    # The search grades its page's hits through `read`.
    graded = LifecycleMap(authorities={("team", "notes"): "primary"})
    monkeypatch.setattr(lifecycle, "read", AsyncMock(return_value=graded))
    (hit,) = (
        await search_over(monkeypatch, reads, [ranked_chunk("team", copy_address("page-1"))])
    ).results
    card = _graded(monkeypatch, reads, "primary")
    out = await _read(_document(page))
    assert out.synced_from == hit.synced_from
    assert out.synced_from == SyncedFrom(
        name="notes", kind="pages", document_id="page-1", synced_at=VERIFIED, uploaded_by=WORKER
    )
    assert out.authority == hit.authority == "primary"
    assert out.model_dump()["authority"] == "primary"
    card.assert_awaited_once_with(ORG, "team", "notes", SOURCE_ID)


async def test_a_mirrored_copy_reads_its_source_s_state_in_the_mirror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a mirrored source's copy, read in the reader's namespace, names another
    origin than its search hit, reads its source's state anywhere but the mirror under
    the source id its stored address ends in, or its grade anywhere but the reader's
    namespace."""
    uri = "https://drive.example.com/f"
    meta = {"source_kind": "gdrive", "source_name": "drive", "source_document_id": "f"}
    stored = page_row(MIRROR, f"{uri}#{MIRROR_SOURCE}", "A native copy", meta)
    reads = Reads(
        [stored],
        {MIRROR: {MIRROR_SOURCE: sync_state(last_complete_at=VERIFIED)}},
        {("team", "drive"): MIRROR_SOURCE},
    )
    card = _graded(monkeypatch, reads, "corroborating")
    out = await _read(_document(stored), namespace="team", uri=uri, mirrored=True)
    assert out.synced_from == SyncedFrom(
        name="drive", kind="gdrive", document_id="f", synced_at=VERIFIED
    )
    assert out.authority == "corroborating"
    assert reads.state_reads == [(ORG, MIRROR, [MIRROR_SOURCE])]
    assert reads.source_reads == [["team"]]
    card.assert_awaited_once_with(ORG, "team", "drive", MIRROR_SOURCE)


async def test_an_ordinary_document_names_no_origin_and_reads_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a writer's own document gets an origin or a grade, or costs a sync
    state, live source or grade read."""
    reads = Reads([], {})
    card = _graded(monkeypatch, reads, "primary")
    own = page_row("team", "docs/rota.md", "Rota", {"source_name": "notes"}, actor="user:alice")
    out = await _read(_document({**own, "source_class": "asserted"}))
    assert (out.synced_from, out.authority) == (None, "unrated")
    card.assert_not_called()
    assert reads.state_reads == [] and reads.source_reads == []


async def test_a_repository_file_names_its_repository_and_reads_no_grade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a repository's file names another origin than its search hit, gets a
    grade, or costs a sync state, live source or grade read: no source is named for a
    repository."""
    reads = Reads([], {})
    card = _graded(monkeypatch, reads, "primary")
    uri = f"{repo_documents.ADDRESS_ROOT}r1:docs/adr.md"
    page = page_row("team", uri, "ADR", {}, actor=REPO_DOCUMENTS_ACTOR)
    out = await _read(_document({**page, "tags": [repo_documents.KIND_TAG]}))
    assert out.synced_from == SyncedFrom(name="repo:r1", kind="repo_file")
    assert out.authority == "unrated"
    card.assert_not_called()
    assert reads.state_reads == [] and reads.source_reads == []


async def test_a_copy_of_no_live_source_or_no_card_reads_unrated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a copy whose source is no longer live is graded, or costs a card read,
    or when a live source with no card reads anything but `unrated`."""
    page = upload_row("team", "page-1")
    reads = Reads([page], {"team": {"notes": sync_state(verified_at=VERIFIED)}})
    card = _graded(monkeypatch, reads, "primary")
    assert (await _read(_document(page))).authority == "unrated"
    card.assert_not_called()
    reads.sources[("team", "notes")] = SOURCE_ID
    card = _graded(monkeypatch, reads, None)
    assert (await _read(_document(page))).authority == "unrated"
    card.assert_awaited_once_with(ORG, "team", "notes", SOURCE_ID)


async def test_a_failed_grade_read_serves_the_copy_unrated_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a grade read that failed fails the read, serves a grade, or is not
    noted; the copy's origin is served either way."""
    page = upload_row("team", "page-1")
    reads = Reads(
        [page],
        {"team": {"notes": sync_state(verified_at=VERIFIED)}},
        {("team", "notes"): SOURCE_ID},
    )
    _graded(monkeypatch, reads, RuntimeError("down"))
    degradations.begin()
    out = await _read(_document(page))
    assert out.authority == "unrated"
    assert out.synced_from is not None and out.synced_from.name == "notes"
    assert any("lifecycle_unread" in note for note in degradations.current())


async def test_a_deleted_copy_s_read_names_no_origin_and_reads_nothing_for_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A search serves no hit of a deleted document, so its read carries no origin or
    grade: fails when a read with `include_superseded` of a deleted copy names either, or
    costs a sync state, live source or grade read."""
    from server.knowledge.app import links_read, source_access
    from server.knowledge.store import documents

    page = upload_row("team", "page-1")
    reads = Reads(
        [page],
        {"team": {"notes": sync_state(verified_at=VERIFIED)}},
        {("team", "notes"): SOURCE_ID},
    )
    card = _graded(monkeypatch, reads, "primary")
    deleted = _document(page).model_copy(update={"superseded_at": WRITTEN})
    monkeypatch.setattr(documents, "get_one", AsyncMock(return_value=deleted))
    monkeypatch.setattr(links_read, "replacers", AsyncMock(return_value={}))
    monkeypatch.setattr(
        source_access, "prepare", AsyncMock(return_value=SimpleNamespace(marked=False))
    )
    get = KnowledgeGetInput(
        org=ORG, namespace="team", source_uri=page["source_uri"], include_superseded=True
    )
    out = await document_reads.handle_knowledge_get(get)
    assert out.found is True and out.superseded is True
    assert (out.synced_from, out.authority) == (None, "unrated")
    card.assert_not_called()
    assert reads.state_reads == [] and reads.source_reads == []
