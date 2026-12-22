"""A serving read of the keyed document head that writes share applies the label condition
to the row it fetched (`label_scope.admits`): a head carrying a removal entry the reader
does not hold answers as missing, and one the reader holds, or one that carries none, is
served as before.

A defect these fail on: a reader of the keyed head (the outline, a download, a citation
check, a section of a document under the Postgres authority, a read at a past time, the
heads without text that held values, discussions, dataset queries and report references
read, a discussion's texts, a dataset read, the addresses a report may name) that serves
the head without the condition, or that leaves out a head the condition keeps.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.knowledge.api.models_citations import CitationRef
from server.knowledge.app import copy_freshness, source_access
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.documents import DocumentRow

ORG, NS, URI = "acme", "team", "notes/plan.md"
ENTRY = "r#0:default_label"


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

    async def head_labels(org: str, ns: str, uris: Any, **_k: Any) -> dict[str, dict[str, Any]]:
        head = {"source_uri": URI, "version": 3, "revision": 1, "title": "Plan"}
        return {URI: head | {"reach_removed": [ENTRY]}} if URI in uris else {}

    async def served(org: str, ns: str, uris: Any, **_k: Any) -> list[str]:
        return list(uris)

    monkeypatch.setattr(documents_repo, "head_labels", head_labels)
    monkeypatch.setattr(copy_freshness, "served", served)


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
    await citations._compared(ORG, {NS: [citations._Document(NS, URI, 0, 0, citing)]}, answers)
    assert answers[0].verdict == ("unchecked" if unheld else "found")
    assert (answers[0].reason == "missing") is unheld


async def test_a_section_of_a_hidden_postgres_head_is_not_live(
    unheld: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import pg
    from server.knowledge.store import pg_documents
    from server.knowledge.store.pg_documents import Head

    async def heads(org: str, ns: str, uris: Any, *, columns: Any = ()) -> dict[str, Head]:
        assert set(label_scope.DEPENDENT_COLUMNS) <= set(columns)
        row = {"content": "The quarterly plan.", "superseded_at": None, "reach_removed": [ENTRY]}
        return {URI: Head(row, False)}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_documents, "heads", heads)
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
    """The heads without text that a source's held values, a discussion's facts, a
    dataset query's versions and a report's references read."""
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
    from server.knowledge.app import query

    _head_labels(monkeypatch)
    asked = SimpleNamespace(org=ORG, namespace=NS)
    versions = await query._live_versions(asked, [URI])  # type: ignore[arg-type]
    assert versions == ({} if unheld else {URI: 3})


async def test_a_report_reference_to_a_hidden_head_finds_nothing(
    unheld: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import report_refs

    _head_labels(monkeypatch)
    ref = f"document:{URI}"
    now = await report_refs.revisions_now(
        {"org": ORG, "namespace": NS}, [ref], admin=False, person=None
    )
    assert now == {ref: None if unheld else 1}


async def test_a_hidden_head_is_no_address_a_report_may_name(unheld: bool) -> None:
    """The label columns are read only while the condition leaves rows of the namespace
    out: otherwise the address check reads the versions alone, as before."""

    class _Rows:
        async def query_all(self, sql: str, params: Any = None, **_k: Any) -> list[Any]:
            assert ("reach_removed" in sql) is unheld
            return [{"source_uri": URI, "version": 3, "reach_removed": [ENTRY]}]

    known = await documents_repo.known_uris(ORG, NS, [URI], ch=_Rows())  # type: ignore[arg-type]
    assert known == (set() if unheld else {URI})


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
