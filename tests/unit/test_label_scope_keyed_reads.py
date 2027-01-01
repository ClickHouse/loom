"""A serving read of the keyed document head that writes share applies the label condition
to the row it fetched (`label_scope.admits`): a head carrying a removal entry the reader
does not hold answers as missing, and one the reader holds, or one that carries none, is
served as before.

A defect these fail on: a reader of the keyed head (the outline, a download, a citation
check, a section of a document under the Postgres authority, a read at a past time, the
heads without text that held values and discussions read, a discussion's texts, a dataset
read, the versions a dataset query reads, the addresses a report may name, the
identifiers a citation check, a report's references, a search at a past time and the
passages a run was served read, the drafts knowledge.get and knowledge.list serve, the
heads with their stored hash that stewardship and a proposal's sources read, and a page
of a search, which reads its parked chunks again at their keys) that serves the head
without the condition, or that leaves out a head the condition keeps; a write's check of
whether a shared row may cite an address that leaves a hidden head out; and a read that
sends the same label read twice.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.core import label_scope, naming
from server.core.label_scope import LabelScope
from server.knowledge.api.models_citations import MAX_DOCUMENT_BYTES, CitationRef
from server.knowledge.app import copy_freshness, source_access
from server.knowledge.domain.drafts import DraftRow
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import past_time as past_store
from server.knowledge.store.documents import DocumentRow
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

ORG, NS, URI = "acme", "team", "notes/plan.md"
ENTRY = "r#0:default_label"
DRAFT_ID = "00000000-0000-4000-8000-000000000001"
PROPOSED = "# Plan\n\nAn agent's edit held for review.\n"


def _install(unheld: bool) -> None:
    """A loader that answers ENTRY unheld for NS, or holds it."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={NS: (ENTRY,)} if unheld else {})

    label_scope.install(loader)


@pytest.fixture(params=[True, False], ids=["unheld", "held"])
def unheld(request: pytest.FixtureRequest) -> Iterator[bool]:
    """Whether the request leaves the entry out."""
    _install(bool(request.param))
    yield bool(request.param)


def _head_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every read of heads without text finds the head at URI, carrying the entry, and no
    source withholds it."""

    async def head_columns(
        org: str, ns: str, uris: Any, *_a: Any, **_k: Any
    ) -> dict[str, dict[str, Any]]:
        head = {"source_uri": URI, "version": 3, "revision": 1, "title": "Plan"}
        return {URI: head | {"reach_removed": [ENTRY]}} if URI in uris else {}

    async def served(org: str, ns: str, uris: Any, **_k: Any) -> list[str]:
        return list(uris)

    monkeypatch.setattr(documents_repo, "head_columns", head_columns)
    monkeypatch.setattr(copy_freshness, "served", served)


# The read of the heads `knowledge.get` serves (`documents.head_reach`), and of the label
# columns apart (`documents.label_hidden`).
_SERVED = "superseded_at, namespace, revision"
# The read of every head with its user and label columns (`documents.share_heads`).
_SHARE = "superseded_at, namespace, user_id"
_LABELS = "SELECT source_uri, version, label_set_id"


def _served_head(
    *, revision: int = 1, text_bytes: int = 19, entries: tuple[str, ...] = (ENTRY,)
) -> dict[str, Any]:
    """The live head at URI under NS as the read of the heads served finds it."""
    return {
        "source_uri": URI,
        "version": 3,
        "superseded_at": None,
        "namespace": NS,
        "revision": revision,
        "label_set_id": 0,
        "input_namespaces": [],
        "reach_removed": [*entries],
        "content_bytes": text_bytes,
    }


def _revision_heads(
    monkeypatch: pytest.MonkeyPatch,
    *,
    revision: int = 2,
    text_bytes: int = 19,
    entries: tuple[str, ...] = (ENTRY,),
) -> RecordingCH:
    """ClickHouse holds a live head at URI, at `revision` and `text_bytes`, carrying
    `entries`, and no source withholds it: what a read of the heads served, of heads
    without text, of their label columns, or of the live versions alone, finds."""
    head = {"source_uri": URI, "version": 3, "revision": revision, "text_bytes": text_bytes}
    labels = {"source_uri": URI, "version": 3, "revision": revision, "namespace": NS}
    labels |= {"label_set_id": 0, "input_namespaces": [], "reach_removed": [*entries]}
    served_head = _served_head(revision=revision, text_bytes=text_bytes, entries=entries)
    ch = RecordingCH().on(_SERVED, [served_head])
    ch.on("content.size AS text_bytes", [head | {"deleted": 0}])
    ch.on("reach_removed", [labels]).on("SELECT source_uri, version FROM", [head])
    ch.install(monkeypatch)

    async def served(org: str, ns: str, uris: Any, **_k: Any) -> list[str]:
        return list(uris)

    monkeypatch.setattr(copy_freshness, "served", served)
    return ch


def _row(**over: Any) -> DocumentRow:
    fields: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "source_uri": URI,
        "doc_id": "00000000-0000-0000-0000-000000000001",
        "content": "The quarterly plan.",
        "version": 3,
        "ingested_at": datetime(2026, 1, 1),
        "revision": 1,
        "reach_removed": [ENTRY],
    }
    return DocumentRow(**(fields | over))


@pytest.fixture
def head(monkeypatch: pytest.MonkeyPatch) -> DocumentRow:
    """The head every keyed read returns, carrying the entry, at an address no source
    withholds, in a namespace no source mirrors."""
    row = _row()

    async def get_one(*_a: Any, **_k: Any) -> DocumentRow:
        return row

    async def get_many(*_a: Any, **_k: Any) -> list[DocumentRow]:
        return [row]

    async def prepare(org: str, namespaces: Any) -> Any:
        return SimpleNamespace(marked=False)

    async def not_hidden(*_a: Any, **_k: Any) -> bool:
        return False

    monkeypatch.setattr(documents_repo, "get_one", get_one)
    monkeypatch.setattr(documents_repo, "get_many_by_uris", get_many)
    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(copy_freshness, "hidden", not_hidden)
    return row


async def test_the_outline_of_a_hidden_head_is_not_found(
    head: DocumentRow, unheld: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeOutlineInput
    from server.knowledge.app import document_reads
    from server.knowledge.store import chunks

    async def no_chunks(*_a: Any, **_k: Any) -> list[Any]:
        return []

    monkeypatch.setattr(chunks, "list_for_doc", no_chunks)
    monkeypatch.setattr(document_reads, "get_embedder", lambda: SimpleNamespace(model_name="m"))
    out = await document_reads.handle_knowledge_outline(
        KnowledgeOutlineInput(org=ORG, namespace=NS, source_uri=URI)
    )
    assert out.found is not unheld


async def test_a_download_of_a_hidden_head_is_404(head: DocumentRow) -> None:
    """Serving the bytes of a head the reader may read is the download tests' case."""
    from server.knowledge.app import download_routes

    _install(unheld=True)
    with pytest.raises(HTTPException) as refused:
        await download_routes._download(ORG, NS, URI, inline=False)
    assert refused.value.status_code == 404


async def test_a_citation_of_a_hidden_head_is_unchecked_as_missing(
    head: DocumentRow, unheld: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import citations

    async def served(org: str, ns: str, uris: Any, **_k: Any) -> list[str]:
        return list(uris)

    monkeypatch.setattr(copy_freshness, "served", served)
    ref = CitationRef(namespace=NS, key=URI, version=head.revision)
    citing = [citations._Pending(index=0, ref=ref, needle="quarterly", token="")]
    answers: dict[int, Any] = {}
    await citations._compared(ORG, {NS: [citations._Document(NS, NS, URI, 0, 0, citing)]}, answers)
    assert answers[0].verdict == ("unchecked" if unheld else "found")
    assert (answers[0].reason == "missing") is unheld


async def test_a_section_of_a_hidden_postgres_head_is_not_live(
    unheld: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import pg
    from server.knowledge.store import document_text, pg_documents
    from server.knowledge.store.pg_documents import Head

    async def heads(org: str, ns: str, uris: Any, *, columns: Any = ()) -> dict[str, Head]:
        assert set(label_scope.DEPENDENT_COLUMNS) <= set(columns)
        row = {"version": 3, "superseded_at": None, "reach_removed": [ENTRY]}
        return {URI: Head(row, False)}

    async def text_at(org: str, ns: str, at: Any, **_: Any) -> dict[str, Any]:
        return {URI: {"content": "The quarterly plan."}}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_documents, "heads", heads)
    monkeypatch.setattr(document_text, "text_at", text_at)
    got = await documents_repo.section_slice(ORG, NS, URI, 4, 13)
    assert (got is None) is unheld
    assert got is None or got.body == "quarterly"


async def test_a_read_at_a_past_time_of_a_hidden_head_answers_as_missing(
    head: DocumentRow, unheld: bool
) -> None:
    from server.knowledge.app import past_time

    assert (await past_time._head(ORG, NS, URI) is None) is unheld


async def test_the_admitted_heads_leave_a_hidden_head_out(
    unheld: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The heads without text that a source's held values and a discussion's facts read."""
    _head_labels(monkeypatch)
    assert (await documents_repo.admitted_heads(ORG, NS, [URI]) == {}) is unheld


async def test_a_dataset_of_a_hidden_head_is_not_found(
    head: DocumentRow, unheld: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeDatasetGetInput
    from server.knowledge.app import datasets
    from server.knowledge.store import datasets as datasets_repo

    async def at_version(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(datasets_repo, "at_version", at_version)
    out = await datasets.handle_knowledge_dataset_get(
        KnowledgeDatasetGetInput(org=ORG, namespace=NS, source_uri=URI)
    )
    assert out.found is not unheld


async def test_a_dataset_query_reads_no_version_of_a_hidden_head(
    unheld: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The version is ClickHouse's live row's, read alone; the label columns are read only
    while the condition leaves rows of the namespace out."""
    from server.knowledge.app import query

    ch = _revision_heads(monkeypatch)
    asked = SimpleNamespace(org=ORG, namespace=NS)
    versions = await query._live_versions(asked, [URI])  # type: ignore[arg-type]
    assert versions == ({} if unheld else {URI: 3})
    assert bool(ch.statements("reach_removed")) is unheld


async def test_a_report_reference_to_a_hidden_head_finds_nothing(
    unheld: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import report_refs

    _revision_heads(monkeypatch)
    ref = f"document:{URI}"
    now = await report_refs.revisions_now(
        {"org": ORG, "namespace": NS}, [ref], admin=False, person=None
    )
    assert now == {ref: None if unheld else 2}


@pytest.mark.parametrize("labelled_org", [True, False], ids=["labelled org", "plain org"])
async def test_a_hidden_head_is_no_address_a_report_may_name(
    unheld: bool, labelled_org: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In an org that may hold a labelled row the address check reads the label columns
    under the namespace and its derived shadow, whose row outranks a tombstone a labelled
    write left (`known_uris`); in one that holds none, the namespace's alone, and the
    label columns only while the condition leaves rows of the namespace out: otherwise it
    reads the versions alone."""
    read: list[tuple[str, bool]] = []

    class _Rows:
        async def query_all(self, sql: str, params: Any = None, **_k: Any) -> list[Any]:
            read.append((params["ns"], "reach_removed" in sql))
            if params["ns"] != NS:
                return []
            return [{"source_uri": URI, "version": 3, "reach_removed": [ENTRY]}]

    async def possible(org: str) -> bool:
        return labelled_org

    monkeypatch.setattr(label_scope, "_labels_possible", possible)
    known = await documents_repo.known_uris(ORG, NS, [URI], ch=_Rows())  # type: ignore[arg-type]
    assert known == (set() if unheld else {URI})
    shadow = naming.shadow_of(NS)
    assert sorted(read) == ([(NS, True), (shadow, True)] if labelled_org else [(NS, unheld)])


async def test_a_discussion_of_a_hidden_head_holds_no_facts_and_no_text(
    head: DocumentRow, unheld: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import discussion_reads
    from server.knowledge.store import discussion_turns

    async def item_rows(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    _head_labels(monkeypatch)
    monkeypatch.setattr(discussion_turns, "item_rows", item_rows)
    facts = await discussion_reads.item_facts(ORG, NS, [URI])
    texts = await discussion_reads.turn_texts(ORG, NS, [(URI, 1)])
    assert (facts == {} and texts == {}) is unheld
    assert unheld or texts == {(URI, 1): head.content}


@pytest.mark.parametrize(
    ("version", "text_bytes", "visible"),
    [(1, 19, "superseded"), (2, MAX_DOCUMENT_BYTES + 1, "too_large")],
    ids=["another version", "oversized"],
)
async def test_a_citation_of_a_hidden_head_is_missing_whatever_its_revision_or_size(
    unheld: bool,
    version: int,
    text_bytes: int,
    visible: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The identifier read answers before the text is read: a hidden head that the
    citation names at another revision, or one past the size bound, answers as missing
    too, so no answer says the document exists or how large it is: its size rides the
    read of the heads served, as do its label columns, and nothing is read apart."""
    from server.knowledge.app import citations

    async def readable(*_a: Any, **_k: Any) -> bool:
        return True

    ch = _revision_heads(monkeypatch, text_bytes=text_bytes)
    monkeypatch.setattr(citations, "reads_named_namespace", readable)
    ref = CitationRef(namespace=NS, key=URI, version=version)
    pending = citations._Pending(index=0, ref=ref, needle="quarterly", token="")
    answers: dict[int, Any] = {}
    needed = await citations._identified(ORG, {NS: [pending]}, answers)
    citations._within_budget(needed, answers)
    assert answers[0].reason == ("missing" if unheld else visible)
    assert len(ch.statements(_SERVED)) == 1 and not ch.statements(_LABELS)
    assert not ch.statements("content.size AS text_bytes")


async def test_a_search_at_a_past_time_keeps_no_hit_of_a_hidden_head(
    unheld: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ingestion live at the time asked carries no entry; today's head does, so the
    document is missing at every time and its passage is not served."""
    from server.knowledge.app import past_time

    async def ingestions_at(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        ingested = datetime(2026, 1, 1)
        return [
            {"source_uri": URI, "doc_version": 2, "read_by_legs": 0, "newest": 2}
            | {"user_id": "-", "ingested_at": ingested}
        ]

    async def not_fenced(*_a: Any, **_k: Any) -> bool:
        return False

    _revision_heads(monkeypatch)
    monkeypatch.setattr(past_store, "ingestions_at", ingestions_at)
    monkeypatch.setattr(past_time, "_fenced", not_fenced)
    asked = SimpleNamespace(org=ORG, namespace=NS)
    at = SimpleNamespace(k=2, k_s=1)
    hit = SimpleNamespace(source_uri=URI, doc_version=2)
    kept, heads = await past_time._kept(
        asked,  # type: ignore[arg-type]
        at,  # type: ignore[arg-type]
        "m",
        [hit],
        past_time._Restores([]),
    )
    assert (kept, set(heads)) == (([], set()) if unheld else ([hit], {URI}))


async def test_the_passages_a_run_was_served_of_a_hidden_head_answer_as_never_stored(
    unheld: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run's receipt names a passage of an ingestion that carries no entry; today's head
    carries one, so neither the passage nor today's revision is returned."""
    from server.knowledge.app import past_time

    async def passages_named(org: str, ns: str, passages: Any, wholes: Any) -> list[Any]:
        ingested = datetime(2026, 1, 1)
        return [
            {"source_uri": u, "doc_version": v, "chunk_idx": i, "content": "The plan."}
            | {"named": 1, "user_id": "-", "ingested_at": ingested, "namespace": NS}
            for u, v, i in passages
        ]

    async def retirements(*_a: Any, **_k: Any) -> dict[Any, Any]:
        return {}

    async def not_fenced(*_a: Any, **_k: Any) -> bool:
        return False

    _revision_heads(monkeypatch)
    monkeypatch.setattr(past_store, "passages_named", passages_named)
    monkeypatch.setattr(past_store, "retirements", retirements)
    monkeypatch.setattr(past_time, "_fenced", not_fenced)
    read = await past_time.passages_as_served(ORG, NS, {URI: [(2, 0)]})
    if unheld:
        assert (read.text, read.stored, read.live) == ({}, frozenset(), {})
    else:
        assert read.text == {(URI, 2, 0): "The plan."} and read.live == {URI: (2, 3)}


async def test_a_narrowed_read_of_the_passages_a_run_was_served_reads_the_labels_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The condition leaves rows of the namespace out, and today's head carries no entry:
    the head the passages are kept by is read for its labels once under each name, the
    namespace and the derived shadow whose row would outrank a tombstone, and not again."""
    from server.knowledge.app import past_time

    async def passages_named(*_a: Any, **_k: Any) -> list[Any]:
        return []

    async def retirements(*_a: Any, **_k: Any) -> dict[Any, Any]:
        return {}

    _install(unheld=True)
    ch = _revision_heads(monkeypatch, entries=())
    monkeypatch.setattr(past_store, "passages_named", passages_named)
    monkeypatch.setattr(past_store, "retirements", retirements)
    read = await past_time.passages_as_served(ORG, NS, {URI: [(2, 0)]})
    assert read.live == {URI: (2, 3)}
    assert sorted(s.params["ns"] for s in ch.statements("reach_removed")) == [NS, f"{NS}~derived"]


def _draft(**over: Any) -> DraftRow:
    """The caller's open draft of URI with its text, built on revision 1 of the head."""
    at = datetime(2026, 1, 2)
    fields: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "source_uri": URI,
        "draft_id": DRAFT_ID,
        "agent": "ci-bot",
        "user_id": "-",
        "session_id": "s1",
        "actor": "",
        "token_creator": "",
        "title": "Plan",
        "description": "",
        "content": PROPOSED,
        "tags": (),
        "metadata": "{}",
        "source_class": "direct",
        "content_sha256": "a" * 64,
        "change_note": "",
        "base_revision": 1,
        "replaces": (),
        "derived_from": "",
        "state": "open",
        "state_note": "",
        "decided_by": "",
        "decided_channel": "",
        "decided_at": None,
        "published_revision": 0,
        "clears": (),
        "keeps_open": (),
        "anchor_commits": (),
        "created_at": at,
        "updated_at": at,
        "version": 1,
        "bytes": len(PROPOSED),
    }
    return DraftRow(**(fields | over))


@pytest.mark.document_drafts
async def test_knowledge_get_serves_no_draft_of_a_hidden_head(
    head: DocumentRow, unheld: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A draft is written over the head's revision: named by `draft_id`, its text is not
    served for a hidden head, and a writer is listed none of its drafts."""
    from server.knowledge.api.models_knowledge import KnowledgeGetInput
    from server.knowledge.app import document_reads
    from server.knowledge.store import document_drafts as drafts_store

    draft = _draft(base_revision=0)  # overtaken by the head: no review read

    async def get(*_a: Any, **_k: Any) -> DraftRow:
        return draft

    async def of_document(*_a: Any, **_k: Any) -> list[DraftRow]:
        return [draft]

    _revision_heads(monkeypatch)
    monkeypatch.setattr(drafts_store, "get", get)
    monkeypatch.setattr(drafts_store, "of_document", of_document)
    out = await document_reads.handle_knowledge_get(
        KnowledgeGetInput(org=ORG, namespace=NS, source_uri=URI, draft_id=DRAFT_ID)
    )
    if unheld:
        assert (out.found, out.your_draft, out.draft, out.drafts) == (False, None, None, [])
    else:
        assert out.draft is not None and out.draft.content == PROPOSED
        assert [d.draft_id for d in out.drafts or []] == [DRAFT_ID]


async def test_knowledge_list_leaves_out_the_drafts_of_a_hidden_head(
    unheld: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The listed draft names the hidden head's revision and title; it is left out, with
    one label read for the drafts' documents."""
    from server.knowledge.app import drafts
    from server.knowledge.store import document_drafts as drafts_store

    async def listed(*_a: Any, **_k: Any) -> list[DraftRow]:
        return [_draft(content="")]

    async def withheld(*_a: Any, **_k: Any) -> copy_freshness.Withheld:
        return copy_freshness.Withheld()

    ch = _revision_heads(monkeypatch, revision=1)
    monkeypatch.setattr(drafts_store, "of_namespaces", listed)
    monkeypatch.setattr(drafts_store, "of_actor", listed)
    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    out = await drafts.listed(ORG, actor="", mine=[NS], writer_namespaces=[NS])
    assert [(d.draft_id, d.state) for d in out] == ([] if unheld else [(DRAFT_ID, "open")])
    assert len(ch.statements("reach_removed")) == int(unheld)


def _hashed_heads(monkeypatch: pytest.MonkeyPatch, *, user_id: str = "-") -> RecordingCH:
    """ClickHouse holds a live head at URI written for `user_id`, carrying the entry, and
    no source withholds it: what a read of heads with their stored hash finds."""
    head = {
        "source_uri": URI,
        "version": 3,
        "content_sha256": "b" * 64,
        "user_id": user_id,
        "revision": 1,
        "deleted": 0,
        "reach_removed": [ENTRY],
    }
    labels = {"source_uri": URI, "version": 3, "label_set_id": 0, "reach_removed": [ENTRY]}
    shared = {**_served_head(), "user_id": user_id}
    ch = RecordingCH().on("content_sha256, user_id", [head])
    ch.on(_SERVED, lambda _sql, params: [_served_head()] if params["ns"] == NS else [])
    ch.on(_SHARE, lambda _sql, params: [shared] if params["ns"] == NS else [])
    ch.on("label_set_id", lambda _sql, params: [labels] if params["ns"] == NS else [])
    ch.install(monkeypatch)

    async def served(org: str, ns: str, uris: Any, **_k: Any) -> list[str]:
        return list(uris)

    monkeypatch.setattr(copy_freshness, "served", served)
    return ch


async def test_a_hidden_head_is_missing_from_stewardship_and_proposal_sources(
    unheld: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The heads with their stored hash that schema checks and suite pins read
    (`document_reads.document_heads`), those stewardship reads
    (`document_reads.document_heads_split`), which shares only the served-head read
    (`served_heads`) with it, and the heads `knowledge.get` serves that a proposal's sources
    read (`source_claims.served_document_heads`): a hidden head reads as no live document, and
    stewardship leaves its target out, as one it holds no item for, rather than reading it
    `missing`. A proposal's sources read the label columns with the heads served;
    `document_heads` reads them only while the condition leaves rows of the namespace out;
    stewardship judges an address under the namespace and its derived shadow, whose rows
    any scope may leave out, so it reads them under each name."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.knowledge.app import document_reads
    from server.memory.app import proposal_sources, stewardship

    ch = _hashed_heads(monkeypatch)
    found = await proposal_sources._documents(ORG, NS, [URI], WHOLE_NAMESPACE)
    assert set(await document_reads.document_heads(ORG, NS, [URI])) == found
    assert len(ch.statements(_SERVED)) == 1
    assert len(ch.statements(_LABELS)) == (1 if unheld else 0)
    heads = await stewardship._document_heads(ORG, NS, [URI])
    if unheld:
        assert heads == {} and found == set()
    else:
        assert heads[URI].revision == 1 and found == {URI}
    names = [s.params["ns"] for s in ch.statements("label_set_id")]
    assert names[-2:] == [NS, naming.shadow_of(NS)]


async def test_a_deleted_hidden_document_stays_hidden_from_stewardship(
    unheld: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deleted document has no live head, and its newest row still carries the entry:
    stewardship judges it hidden from a caller who does not hold the entry, so its
    target is left out rather than read `missing`, and read `missing` by one who does."""
    from server.knowledge.app import document_reads
    from server.memory.app import stewardship
    from server.memory.domain import stewardship as rules

    deleted = {
        "source_uri": URI,
        "version": 4,
        "superseded_at": "2026-01-02 00:00:00",
        "label_set_id": 0,
        "reach_removed": [ENTRY],
    }
    ch = RecordingCH().on("content_sha256, user_id", [])
    ch.on("reach_removed", lambda _sql, params: [deleted] if params["ns"] == NS else [])
    ch.install(monkeypatch)

    async def served(org: str, ns: str, uris: Any, **_k: Any) -> list[str]:
        return list(uris)

    monkeypatch.setattr(copy_freshness, "served", served)
    live, hidden = await document_reads.document_heads_split(ORG, NS, [URI])
    assert (live, hidden) == ({}, {URI} if unheld else set())
    heads = await stewardship._document_heads(ORG, NS, [URI])
    assert heads == ({} if unheld else {URI: rules.ABSENT})


async def test_a_shared_write_citing_one_users_head_is_refused_only_when_the_writer_reads_it(
    unheld: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether a row every reader of the namespace reads may cite an address is decided
    on every head, read whatever the writer may read: one user's document is refused when
    the writer reads it, and one an entry hides from the writer answers as no document,
    as the check answers it missing, on the label columns read beside the heads, with no
    label read apart."""
    from server.knowledge.api.models_citations import Citation
    from server.knowledge.app import citations

    ch = _hashed_heads(monkeypatch, user_id="alice")
    cited = Citation.model_validate({"ref": {"key": URI, "version": 1}, "quote": "plan"})
    assert await citations.first_unshared(ORG, NS, [cited]) == (None if unheld else 0)
    assert [s.params["ns"] for s in ch.statements(_SHARE)] == [NS, f"{NS}~derived"]
    assert not ch.statements(_LABELS)


_MODEL = "acme-embed"
_SHOWN = "notes/open.md"


def _chunk(uri: str, *entries: str) -> str:
    """One embedded chunk of `uri` at version 3 under `_MODEL`, carrying `entries`."""
    return (
        "INSERT INTO loom.chunks (org, namespace, embedding_model, source_uri, chunk_idx, "
        "doc_version, content, embedding_dim, embedding, reach_removed) VALUES "
        f"('{ORG}', '{NS}', '{_MODEL}', '{uri}', 0, 3, 'The quarterly plan.', 3072, "
        f"arrayWithConstant(3072, toBFloat16(0.1)), {list(entries)})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_parked_chunk_of_a_hidden_document_counts_as_changed_since_the_page(
    unheld: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page reads each parked chunk again at its key under the fresh search's scope
    (`search._where`), here on the real chunk tables: a chunk carrying an entry the
    reader does not hold is not served and counts as `changed_since_page`, and the page
    serves the others in parked order."""
    from server.auth.context import principal_of, set_current_auth
    from server.auth.jwt import AuthInfo
    from server.knowledge.app import parked_reads
    from server.memory.app.loom_search import parked
    from server.operations.base import Role

    async def readable(org: str, namespace: str, names: list[str]) -> list[str]:
        return names

    async def dressed(input: Any, hits: list[Any], **_k: Any) -> list[Any]:
        return hits

    async def withheld(*_a: Any, **_k: Any) -> copy_freshness.Withheld:
        return copy_freshness.Withheld()

    async def no_narrowing(org: str, namespaces: Any) -> None:
        return None

    tables = LocalCH(
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        _chunk(URI, ENTRY),
        _chunk(_SHOWN),
    )
    monkeypatch.setattr(parked_reads, "get_client", lambda: tables)
    monkeypatch.setattr(parked_reads, "get_embedder", lambda: SimpleNamespace(model_name=_MODEL))
    monkeypatch.setattr(parked_reads, "readable_subset", readable)
    monkeypatch.setattr(parked_reads, "dressed_hits", dressed)
    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    monkeypatch.setattr(parked, "narrow_to", no_narrowing)
    reader = AuthInfo(
        subject="alice", org=ORG, namespaces=(NS,), roles=(Role.VIEWER,), is_service_account=False
    )
    refs = [
        {"section": "knowledge", "ns": NS, "uri": uri, "chunk": 0, "doc_version": 3}
        for uri in (URI, _SHOWN)
    ]
    set_current_auth(reader)
    try:
        blob = {
            "v": parked.PAGE_VERSION_REFS,
            "op": "knowledge.search",
            "principal": principal_of(reader),
            "args": {"org": ORG, "namespace": NS, "query": "plan", "lifecycle": "include"},
            "refs": refs,
        }
        answer = await parked.serve_page(op="knowledge.search", found=("page/k", 0, blob))
    finally:
        set_current_auth(None)
    assert answer is not None
    served = [hit.source_uri for hit in answer.hits("knowledge")]
    assert served == ([_SHOWN] if unheld else [URI, _SHOWN])
    cov = parked.page_coverage(answer, view="full")
    assert cov.withheld == ({"changed_since_page": 1} if unheld else {})


_SHADOW, _LABEL = naming.shadow_of(NS), 7
_LABELLED = "notes/labelled.md"


def _shadow_chunk(uri: str) -> str:
    """One embedded chunk of `uri` at version 3 under `_MODEL`, stored in NS's derived
    shadow under the label set `_LABEL`: a labelled document's."""
    return (
        "INSERT INTO loom.chunks (org, namespace, embedding_model, source_uri, chunk_idx, "
        "doc_version, content, embedding_dim, embedding, label_set_id) VALUES "
        f"('{ORG}', '{_SHADOW}', '{_MODEL}', '{uri}', 0, 3, 'The labelled plan.', 3072, "
        f"arrayWithConstant(3072, toBFloat16(0.1)), {_LABEL})"
    )


async def _labelled_page(
    monkeypatch: pytest.MonkeyPatch, *, read: str, addressed: str, uri: str
) -> tuple[Any, list[tuple[str, list[str]]], list[str]]:
    """A page addressed to `addressed`, read by a viewer of it and of NS, of two parked
    refs: `uri` in NS's derived shadow, then `_SHOWN` in NS. The chunk tables hold the
    labelled chunk of `_LABELLED` and `_SHOWN`'s. The reader's label scope of NS reads the
    set `_LABEL` (`holds`), lost it (`lost`), or could not be read (`unread`: the label
    sets and the removals unread). The gate refuses every caller a derived shadow, as
    `authz.check_preamble` does. The page's answer, each statement it sent with the names
    of its parameters, and each namespace the gate was asked, then each whose capture
    consent narrowed the page (`consent:<namespace>`)."""
    from server.auth import authz
    from server.auth.context import principal_of, set_current_auth
    from server.auth.jwt import AuthInfo
    from server.knowledge.app import parked_reads
    from server.memory.app.loom_search import parked
    from server.operations.base import Role
    from tests.unit.clickhouse_local import RecordedCH

    asked: list[str] = []

    async def gate(auth: Any, role: Any, org: Any = None, namespace: Any = None, **_k: Any) -> None:
        asked.append(namespace)
        if naming.is_reserved_name(namespace) or namespace not in auth.namespaces:
            raise PermissionError(f"no {role} on {namespace}")

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        if read == "holds":
            return LabelScope(targets=targets, shadows={_SHADOW: (_LABEL,)})
        if read == "lost":
            return LabelScope(targets=targets)
        return LabelScope(targets=targets, summary_unread=True, shadows_unread=True)

    async def dressed(input: Any, hits: list[Any], **_k: Any) -> list[Any]:
        return hits

    async def withheld(*_a: Any, **_k: Any) -> copy_freshness.Withheld:
        return copy_freshness.Withheld()

    async def narrow(org: str, namespaces: list[str]) -> None:
        asked.extend(f"consent:{ns}" for ns in namespaces)

    tables = RecordedCH(
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        _shadow_chunk(_LABELLED),
        _chunk(_SHOWN),
    )
    label_scope.install(loader)
    monkeypatch.setattr(authz, "check_authorized", gate)
    monkeypatch.setattr(parked_reads, "get_client", lambda: tables)
    monkeypatch.setattr(parked_reads, "get_embedder", lambda: SimpleNamespace(model_name=_MODEL))
    monkeypatch.setattr(parked_reads, "dressed_hits", dressed)
    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    monkeypatch.setattr(parked, "narrow_to", narrow)
    reader = AuthInfo(
        subject="alice",
        org=ORG,
        namespaces=tuple(sorted({addressed, NS})),
        roles=(Role.VIEWER,),
        is_service_account=False,
    )
    refs = [
        {"section": "knowledge", "ns": ns, "uri": u, "chunk": 0, "doc_version": 3}
        for ns, u in ((_SHADOW, uri), (NS, _SHOWN))
    ]
    set_current_auth(reader)
    try:
        blob = {
            "v": parked.PAGE_VERSION_REFS,
            "op": "knowledge.search",
            "principal": principal_of(reader),
            "args": {"org": ORG, "namespace": addressed, "query": "plan", "lifecycle": "include"},
            "refs": refs,
        }
        answer = await parked.serve_page(op="knowledge.search", found=("page/k", 0, blob))
    finally:
        set_current_auth(None)
    assert answer is not None
    sent = [(sql, sorted(params)) for sql, params, _ in tables.answers]
    return answer, sent, asked


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("addressed", [NS, "home"], ids=["own", "other"])
@pytest.mark.parametrize("read", ["holds", "lost", "unread"])
async def test_a_parked_chunk_of_a_labelled_document_is_read_under_its_targets_label_scope(
    monkeypatch: pytest.MonkeyPatch, read: str, addressed: str
) -> None:
    """A labelled document's parked chunk names the derived shadow that stores it, which
    the gate refuses every caller and which has no consent of its own (it resolves to the
    operator default): the page asks the reach and the consent of its target and reads the
    chunk again under the target's label scope, here on the real chunk tables. A reader
    who holds the label set is served it in parked order. One who lost the set since the
    page was parked, or whose label state could not be read, is answered as for a chunk
    gone since: counted `changed_since_page`, with the same statements sent, so neither
    the counts, the cursor nor the reads tell the two apart."""
    from server.memory.app.loom_search import parked

    holds = read == "holds"
    answer, sent, asked = await _labelled_page(
        monkeypatch, read=read, addressed=addressed, uri=_LABELLED
    )
    served = [hit.source_uri for hit in answer.hits("knowledge")]
    assert served == ([_LABELLED, _SHOWN] if holds else [_SHOWN])
    cov = parked.page_coverage(answer, view="full")
    assert cov.withheld == ({} if holds else {"changed_since_page": 1})
    # The reach and the capture consent asked are the target's, as the search's were.
    consent = [f"consent:{ns}" for ns in sorted({addressed, NS})]
    assert asked == (consent if addressed == NS else [*consent, NS])
    if holds:
        return
    gone, gone_sent, _ = await _labelled_page(
        monkeypatch, read=read, addressed=addressed, uri="notes/gone.md"
    )
    cut = parked.page_coverage(gone, view="full")

    def shape(page: Any) -> tuple[Any, ...]:
        # Each served hit by its index and address: its write time is the table's own.
        served = {s: [(i, h.source_uri) for i, h in hits] for s, hits in page.served.items()}
        return served, page.failed, page.end, page.unread, page.applied

    assert shape(answer) == shape(gone)
    assert cov == cut and sent == gone_sent
