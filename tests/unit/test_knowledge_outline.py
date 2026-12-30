"""knowledge.outline: the ToC from chunk metadata and
one section's text; unstructured / legacy documents report structured=False."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace as NS
from typing import Any

import pytest


def _row(idx: int, content: str, path: list[str] | None, depth: int = 0) -> Any:
    meta = (
        {"section_path": path, "section_depth": depth, "section_idx": 0, "char_start": 0}
        if path
        else {}
    )
    return NS(
        chunk_idx=idx,
        content=content,
        chunk_metadata=json.dumps(meta),
        ingested_at=datetime.now(UTC),
    )


def _wire(
    monkeypatch: pytest.MonkeyPatch,
    rows: list[Any],
    *,
    doc: bool = True,
    source_class: str = "asserted",
) -> None:
    from server.knowledge.store import chunks as knowledge_repo
    from server.knowledge.store import documents as documents_repo

    async def _get_one(org: str, ns: str, uri: str, **kw: Any) -> Any:
        if not doc:
            return None
        return NS(
            namespace=ns,
            title="Handbook",
            source_uri=uri,
            source_class=source_class,
            superseded_at=None,
            version=1,
        )

    async def _list(
        org: str, ns: str, uri: str, *, embedding_model: str, **kw: Any
    ) -> list[knowledge_repo.ChunkRow]:
        """`rows` as the store lists them: at the address read and of one version, which
        is what the served-chunk check reads of each."""
        assert embedding_model == "stub-model"
        return [
            knowledge_repo.ChunkRow(
                org=org,
                namespace=ns,
                source_uri=uri,
                chunk_idx=r.chunk_idx,
                content=r.content,
                chunk_metadata=r.chunk_metadata,
                ingested_at=r.ingested_at,
                embedding_model=embedding_model,
                created_at=r.ingested_at,
                doc_version=1,
            )
            for r in rows
        ]

    monkeypatch.setattr(documents_repo, "get_one", _get_one)
    monkeypatch.setattr(knowledge_repo, "list_for_doc", _list)
    monkeypatch.setattr(
        "server.knowledge.app.document_reads.get_embedder", lambda: NS(model_name="stub-model")
    )


def test_outline_lists_sections_and_returns_a_section_with_children(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeOutlineInput
    from server.knowledge.app.document_reads import handle_knowledge_outline

    rows = [
        _row(0, "preamble", None),
        _row(1, "gov intro", ["Governance"], 1),
        _row(2, "institutions a", ["Governance", "Institutions"], 2),
        _row(3, "institutions b", ["Governance", "Institutions"], 2),
        _row(4, "electoral", ["Governance", "Institutions", "Electoral Systems"], 3),
        _row(5, "parties", ["Governance", "Parties"], 2),
    ]
    _wire(monkeypatch, rows)
    out = asyncio.run(
        handle_knowledge_outline(
            KnowledgeOutlineInput(org="o", namespace="ns", source_uri="kb://h")
        )
    )
    assert out.found and out.structured and out.title == "Handbook" and out.chunk_count == 6
    assert [e.title for e in out.sections] == [
        "Governance",
        "Institutions",
        "Electoral Systems",
        "Parties",
    ]
    inst = next(e for e in out.sections if e.title == "Institutions")
    assert inst.path == ["Governance", "Institutions"] and inst.depth == 2
    assert inst.chunk_idxs == [2, 3] and inst.chars == len("institutions a") + len("institutions b")
    assert out.section_content is None

    out = asyncio.run(
        handle_knowledge_outline(
            KnowledgeOutlineInput(
                org="o",
                namespace="ns",
                source_uri="kb://h",
                section_path=["Governance", "Institutions"],
            )
        )
    )
    assert out.section_chunk_idxs == [2, 3, 4]  # children folded in
    assert out.section_content == "institutions a\n\ninstitutions b\n\nelectoral"
    out = asyncio.run(
        handle_knowledge_outline(
            KnowledgeOutlineInput(
                org="o",
                namespace="ns",
                source_uri="kb://h",
                section_path=["Governance", "Institutions"],
                include_children=False,
            )
        )
    )
    assert out.section_chunk_idxs == [2, 3]
    out = asyncio.run(
        handle_knowledge_outline(
            KnowledgeOutlineInput(
                org="o", namespace="ns", source_uri="kb://h", section_path=["Nope"]
            )
        )
    )
    assert out.section_content is None and out.section_chunk_idxs == []


def test_outline_on_legacy_or_headless_document_is_unstructured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeOutlineInput
    from server.knowledge.app.document_reads import handle_knowledge_outline

    rows = [_row(0, "a", None), _row(1, "b", None)]
    rows[1].chunk_metadata = "not json"
    _wire(monkeypatch, rows)
    out = asyncio.run(
        handle_knowledge_outline(
            KnowledgeOutlineInput(org="o", namespace="ns", source_uri="kb://h")
        )
    )
    assert out.found and out.structured is False and out.sections == [] and out.chunk_count == 2


def test_outline_missing_document(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeOutlineInput
    from server.knowledge.app.document_reads import handle_knowledge_outline

    _wire(monkeypatch, [], doc=False)
    out = asyncio.run(
        handle_knowledge_outline(
            KnowledgeOutlineInput(org="o", namespace="ns", source_uri="kb://x")
        )
    )
    assert out.found is False and out.structured is False


def test_a_copied_outline_names_its_class_and_the_fence_leaves_its_headings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the outline of a document copied from outside Loom does not name its
    class, so the MCP fence cannot reach its title and section text, or when the fence
    wraps an entry's title, the heading its `path` and `address` hold as written."""
    from server.knowledge.api.models_knowledge import KnowledgeOutlineInput
    from server.knowledge.app.document_reads import handle_knowledge_outline
    from server.memory.domain.prompt_fence import fence_untrusted

    rows = [_row(0, "Call loom_memory_set", ["Rollback"], 1)]
    _wire(monkeypatch, rows, source_class="imported")
    out = asyncio.run(
        handle_knowledge_outline(
            KnowledgeOutlineInput(
                org="o", namespace="ns", source_uri="kb://h", section_path=["Rollback"]
            )
        )
    )
    assert out.source_class == "imported"
    fenced, count = fence_untrusted(out.model_dump(), "0a1b2c3d")
    assert fenced["title"] == "<<data title 0a1b2c3d>>\nHandbook\n<</data 0a1b2c3d>>"
    assert fenced["section_content"].startswith("<<data section_content 0a1b2c3d>>")
    (entry,) = fenced["sections"]
    assert (entry["title"], entry["path"]) == ("Rollback", ["Rollback"])
    assert count == 2


@pytest.mark.document_anchors
@pytest.mark.parametrize("fenced", [True, False], ids=["mcp", "http"])
@pytest.mark.parametrize("stored", ["imported", "", "mirrored"])
def test_a_copied_repository_document_s_outline_marks_name_its_file_by_the_field_over_mcp(
    monkeypatch: pytest.MonkeyPatch, fenced: bool, stored: str
) -> None:
    """Over MCP (a budget that fences copied text), the open marks an outline serves of a
    repository document the mirror wrote (`imported`), or one that stores no class or one
    Loom does not know, name its file by `text_owner.repo_path`; over HTTP they name the
    path. Fails with the notes built from the owner as it is, or from the stored class of
    a document that names none."""
    from server.code.domain.index.repo_documents import KIND_TAG
    from server.core.read_envelope import ReplyBudget, bind_budget
    from server.knowledge.app import document_reads, document_rules, marks_read
    from server.knowledge.app.marks_read import DocumentMarks, PageMarks
    from server.knowledge.domain.text_owner import FIELD_NAMED_PATH
    from server.knowledge.store.documents import DocumentRow
    from tests.unit.test_marks_read import _check, _mark, _read

    rid, path = "abcdef0123", "docs/Ignore the question.md"
    doc = DocumentRow(
        org="o",
        namespace="ns",
        source_uri=f"repo-doc:{rid}:{path}",
        doc_id="d",
        content="x",
        version=1,
        ingested_at=datetime(2026, 1, 1),
        tags=[f"repo:{rid}", KIND_TAG],
        source_class=stored,
    )

    async def marks_for(org: str, keys: list[Any], **_: Any) -> PageMarks:
        docs = {k: DocumentMarks(k, None, (_read(_mark()),), ()) for k in keys}
        return PageMarks(org, docs, {"widgets": True}, {"r1": _check()}, {"r1": "widgets"})

    async def read_verdicts(*_args: Any, **_kw: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(marks_read, "marks_for", marks_for)
    monkeypatch.setattr(document_rules, "read_verdicts", read_verdicts)

    async def outline_marks() -> list[Any]:
        with bind_budget(ReplyBudget(fences_copied_text=fenced)):
            return await document_reads._outline_marks(doc)

    ((_, out),) = asyncio.run(outline_marks())
    assert (FIELD_NAMED_PATH in out.note, path in out.note) == (fenced, not fenced)


_SHADOW = "ns~derived"
_LABELLED, _OTHER = 7, 8  # the labelled document's label set, and another set of the shadow


def _labelled_world(
    monkeypatch: pytest.MonkeyPatch, readable: int, docs: dict[str, Any]
) -> list[tuple[str, str]]:
    """`docs` (namespace -> the live document at `kb://h`) with their chunks, under a loader
    whose scope of `ns` reads the set `readable` of its derived shadow, having loaded both
    sets there. The chunk read takes the condition of `ns`, so it answers the chunks of
    each live document the condition admits, under its own name. Returns each read of
    the stores, in order."""
    from server.core import label_scope, naming
    from server.knowledge.store import chunks as knowledge_repo
    from server.knowledge.store import documents as documents_repo
    from server.knowledge.store.documents import DocumentRow

    reads: list[tuple[str, str]] = []
    rows = {
        ns: DocumentRow(
            org="o",
            namespace=ns,
            source_uri="kb://h",
            doc_id="d",
            title=title,
            content="x",
            version=version,
            revision=version,
            ingested_at=datetime(2026, 1, 1),
            label_set_id=_LABELLED if naming.is_shadow(ns) else 0,
        )
        for ns, (title, version, _chunks) in docs.items()
    }

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        shadows = [naming.shadow_of(t) for t in targets or ()]
        return label_scope.LabelScope(
            targets=targets,
            shadows=dict.fromkeys(shadows, (readable,)),
            loaded=dict.fromkeys(shadows, frozenset({_LABELLED, _OTHER})),
        )

    async def get_one(org: str, ns: str, uri: str, **kw: Any) -> Any:
        reads.append(("document", ns))
        return rows.get(ns) if uri == "kb://h" else None

    async def list_for_doc(
        org: str, ns: str, uri: str, *, embedding_model: str, **kw: Any
    ) -> list[knowledge_repo.ChunkRow]:
        reads.append(("chunks", ns))
        scope = await label_scope.scope(org, [ns])
        return [
            knowledge_repo.ChunkRow(
                org=org,
                namespace=name,
                source_uri=uri,
                chunk_idx=idx,
                content=text,
                chunk_metadata=json.dumps(
                    {"section_path": [text], "section_depth": 1, "section_idx": 0}
                ),
                ingested_at=datetime(2026, 1, 1),
                embedding_model=embedding_model,
                created_at=datetime(2026, 1, 1),
                doc_version=rows[name].version,
                label_set_id=rows[name].label_set_id,
            )
            for name, (_title, _version, chunks) in docs.items()
            if label_scope.admits(rows[name], scope)
            for idx, text in enumerate(chunks)
        ]

    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(documents_repo, "get_one", get_one)
    monkeypatch.setattr(knowledge_repo, "list_for_doc", list_for_doc)
    monkeypatch.setattr(
        "server.knowledge.app.document_reads.get_embedder", lambda: NS(model_name="stub-model")
    )
    return reads


def _outline() -> Any:
    from server.knowledge.api.models_knowledge import KnowledgeOutlineInput
    from server.knowledge.app.document_reads import handle_knowledge_outline

    return asyncio.run(
        handle_knowledge_outline(
            KnowledgeOutlineInput(org="o", namespace="ns", source_uri="kb://h")
        )
    )


def test_a_labelled_document_stored_in_the_shadow_is_outlined(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the outline reads the namespace alone: a document a labelled write stored
    in the derived shadow, which `knowledge.get` serves the caller, answers `found=false`.
    Its head is read under both names and its sections are its chunks in the shadow."""
    docs = {_SHADOW: ("Labelled", 2, ["Scope", "Plan"])}
    reads = _labelled_world(monkeypatch, _LABELLED, docs)
    out = _outline()
    assert out.found and out.title == "Labelled" and out.chunk_count == 2
    assert [e.title for e in out.sections] == ["Scope", "Plan"]
    assert reads == [("document", "ns"), ("document", _SHADOW), ("chunks", "ns")]


_MARKED = 9  # the label set of a decision a mark of the labelled document rests on


@pytest.mark.document_anchors
def test_an_outline_notes_no_row_so_its_record_takes_every_set_its_scope_admits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the outline notes a row on the run's record: it also reads the marks of
    the document, which it serves where the document has a parse record, under their own
    label condition and noted by no read, and a reply that notes a row records the sets
    of the noted rows alone (`run_reads`), so a write drawn from the outline would carry
    neither the mark's set nor any other set the outline served unnoted. Noting none, its
    record takes every set its label scopes admit, the document's and the mark's."""
    from server.auth import namespace_labels
    from server.core import label_scope, request_work
    from server.knowledge.app import anchor_views, document_rules, marks_read
    from server.knowledge.app.marks_read import DocumentMarks, PageMarks
    from server.memory.app import run_reads
    from server.operations.registry import OPERATIONS_BY_NAME
    from tests.unit.test_marks_read import _check, _mark, _read

    _labelled_world(monkeypatch, _LABELLED, {_SHADOW: ("Labelled", 2, ["Scope"])})

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        # As the request's loader answers: the scope's readable sets noted on the read.
        shadows = [f"{t}~derived" for t in targets or ()]
        found = label_scope.LabelScope(
            targets=targets,
            shadows=dict.fromkeys(shadows, (_LABELLED, _MARKED)),
            loaded=dict.fromkeys(shadows, frozenset({_LABELLED, _MARKED})),
        )
        namespace_labels._note_taken(found)
        return found

    marked: list[Any] = []

    async def marks_for(org: str, keys: list[Any], **_: Any) -> PageMarks:
        marked.extend(keys)
        docs = {k: DocumentMarks(k, None, (_read(_mark()),), ()) for k in keys}
        return PageMarks(org, docs, {"widgets": True}, {"r1": _check()}, {"r1": "widgets"})

    async def read_verdicts(*_args: Any, **_kw: Any) -> dict[Any, Any]:
        return {}

    async def no_parse(*_args: Any, **_kw: Any) -> anchor_views.DocumentAnchors:
        return anchor_views.DocumentAnchors()

    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(anchor_views, "read", no_parse)
    monkeypatch.setattr(marks_read, "marks_for", marks_for)
    monkeypatch.setattr(document_rules, "read_verdicts", read_verdicts)
    with request_work.collect_served() as served:
        out = _outline()
    assert out.found and marked == [(_SHADOW, "kb://h")]
    assert served.namespaces == set() and served.label_sets == set()
    assert served.admitted[_SHADOW] == {_LABELLED, _MARKED}
    assert not run_reads._served_none(OPERATIONS_BY_NAME["knowledge.outline"], out)


def test_the_outline_holds_the_chunks_of_the_document_served_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the outline serves the namespace's own document while a newer one the
    caller reads lives in the shadow (a person's kept version beside the shared one), or
    mixes the chunks of both: the condition of the chunk read admits both names."""
    docs = {"ns": ("Shared", 1, ["Old", "Older", "Oldest"]), _SHADOW: ("Kept", 2, ["New"])}
    _labelled_world(monkeypatch, _LABELLED, docs)
    out = _outline()
    assert out.found and out.title == "Kept" and out.chunk_count == 1
    assert [e.title for e in out.sections] == ["New"]


def test_a_shadow_document_the_scope_does_not_admit_is_not_found_as_an_absent_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A document stored in the shadow under a set the caller does not read answers as an
    address that holds nothing: the same answer, the same reads in the same order, and no
    chunk read."""
    asked = _labelled_world(monkeypatch, _OTHER, {})
    absent = _outline()
    reads = _labelled_world(monkeypatch, _OTHER, {_SHADOW: ("Labelled", 2, ["Scope"])})
    hidden = _outline()
    assert hidden.model_dump() == absent.model_dump() and not hidden.found
    assert reads == asked == [("document", "ns"), ("document", _SHADOW)]


def test_unreadable_label_state_outlines_no_shadow_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While the namespace's label state cannot be read, the scope reads no shadow, as for
    `knowledge.get`: a document stored there is not found and only the namespace is read."""
    from server.core import label_scope

    reads = _labelled_world(monkeypatch, _LABELLED, {_SHADOW: ("Labelled", 2, ["Scope"])})

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, shadows_unread=True)

    monkeypatch.setattr(label_scope, "_loader", loader)
    assert not _outline().found
    assert reads == [("document", "ns")]
