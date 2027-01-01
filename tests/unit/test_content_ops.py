"""The knowledge ops in Postgres mode over content shards (server/knowledge/app/content_ops.py):
each read handler's Postgres-mode branch answers from the shard reads with main's output
model, a text write commits to its namespace's writers, an argument the shard reads do not
serve is refused before any read, and ClickHouse-only never imports the module. On fakes;
tests/integration/test_content_ops_pg.py runs the ops on ClickHouse and Postgres."""

from __future__ import annotations

import ast
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope, pg
from server.core.errors import BackendUnavailableError, ValidationError
from server.knowledge.api.models_grep import KnowledgeGrepInput
from server.knowledge.api.models_knowledge import (
    KnowledgeGetInput,
    KnowledgeListInput,
    KnowledgeOutlineInput,
    KnowledgeSearchInput,
)
from server.knowledge.app import (
    content_documents,
    content_ops,
    content_search,
    document_reads,
    field_masking,
    grep,
    knowledge_search,
    shard_reads,
)
from server.knowledge.app.shard_reads import (
    ContentDocument,
    ContentGet,
    ContentGrep,
    ContentListing,
    ContentOutline,
    ContentOutlineRead,
    GrepPlace,
    ListedDocument,
    OutlineChunk,
)
from server.knowledge.domain.document_gate import DocumentAdmission
from server.knowledge.domain.grep_match import Found

ROOT = Path(__file__).resolve().parents[2]
AT = datetime(2026, 1, 2, tzinfo=UTC)
PRINCIPALS = frozenset({b"anyone"})


@pytest.fixture
def reader(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The request's plan and principals, its label scope and masking, all fakes; the
    namespaces each read resolved, in order."""
    asked: list[Any] = []

    async def read_as(org: str, namespaces: Any) -> tuple[Any, frozenset[bytes]]:
        asked.append(list(namespaces))
        return object(), PRINCIPALS

    async def scope(org: str, targets: Any) -> None:
        return None

    async def unmasked(*_: Any) -> None:
        return None

    monkeypatch.setattr(content_ops, "_reader", read_as)
    monkeypatch.setattr(label_scope, "scope", scope)
    for name in ("mask_document", "mask_grep_lines", "mask_outline"):
        monkeypatch.setattr(field_masking, name, unmasked)
    return asked


def _document(**changes: Any) -> ContentDocument:
    fields: dict[str, Any] = {
        "namespace": "docs",
        "source_uri": "notes/a.md",
        "title": "A",
        "tags": ("x",),
        "revision": 3,
        "content_version": 7,
        "content_sha256": "ab" * 32,
        "state": "live",
        "source_link": "",
        "source_class": "user_authored",
        "author_kind": "person",
        "actor": "alice",
        "user_id": "-",
        "agent": "-",
        "session_id": "-",
        "ins_time": AT,
        "text": "hello world",
        "passages": (),
        "omitted": 0,
    }
    return ContentDocument(**(fields | changes))


# -- refusals -----------------------------------------------------------------------------


def test_an_argument_the_shards_do_not_serve_is_refused_by_name() -> None:
    sent = KnowledgeListInput(org="acme", namespace="docs", tags_none=["x"], since=AT)
    with pytest.raises(ValidationError) as refused:
        content_ops.refuse_unserved(sent, content_ops.LIST_SERVED)
    assert refused.value.extra == {
        "reason": content_ops.NOT_SERVED,
        "fields": ["since", "tags_none"],
    }


def test_defaults_sent_and_every_reads_common_fields_are_not_refused() -> None:
    sent = KnowledgeListInput(
        org="acme", namespace="docs", tags_none=[], include_superseded=True, audience="bob"
    )
    content_ops.refuse_unserved(sent, content_ops.LIST_SERVED)


# -- the reads ----------------------------------------------------------------------------


async def test_get_serves_the_document_with_mains_answer(
    reader: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: dict[str, Any] = {}

    async def get(org: str, namespace: str, uri: str, principals: Any, **kw: Any) -> ContentGet:
        asked.update(kw, principals=principals)
        return ContentGet(_document(), [])

    monkeypatch.setattr(shard_reads, "get", get)
    sent = KnowledgeGetInput(org="acme", namespace="docs", source_uri="notes/a.md", revision=3)
    out = await content_ops.get(sent, None)
    assert (out.found, out.content, out.revision, out.doc_version) == (True, "hello world", 3, 7)
    assert (out.title, out.tags, out.superseded, out.ingested_at) == ("A", ["x"], False, AT)
    assert asked["revision"] == 3 and asked["principals"] == PRINCIPALS
    assert out.complete and out.range is not None and out.range.char_end == len("hello world")


async def test_get_of_nothing_answers_not_found(
    reader: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def get(*_: Any, **__: Any) -> ContentGet:
        return ContentGet(None, [])

    monkeypatch.setattr(shard_reads, "get", get)
    sent = KnowledgeGetInput(org="acme", namespace="docs", source_uri="gone.md")
    out = await content_ops.get(sent, None)
    assert (out.found, out.source_uri, out.content) == (False, "gone.md", None)


async def test_list_pages_by_a_cursor_bound_to_its_request(
    reader: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    afters: list[bytes | None] = []

    async def list_page(org: str, namespace: str, principals: Any, **kw: Any) -> ContentListing:
        afters.append(kw["after"])
        listed = ListedDocument("notes/a.md", "A", ("x",), 3, 7, 2, False, "-", "-", "user", AT)
        return ContentListing([listed], b"\x01" * 16, [])

    monkeypatch.setattr(shard_reads, "list_page", list_page)
    first = await content_ops.list_documents(KnowledgeListInput(org="acme", namespace="docs"))
    assert [(r.source_uri, r.chunk_count, r.superseded) for r in first.rows] == [
        ("notes/a.md", 2, False)
    ]
    assert first.next_cursor is not None
    again = KnowledgeListInput(org="acme", namespace="docs", cursor=first.next_cursor)
    await content_ops.list_documents(again)
    assert afters == [None, b"\x01" * 16]
    other = KnowledgeListInput(org="acme", namespace="docs", tags=["y"], cursor=first.next_cursor)
    with pytest.raises(ValidationError):
        await content_ops.list_documents(other)


async def test_grep_pages_by_the_place_its_read_answers(
    reader: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    afters: list[GrepPlace | None] = []

    async def readable(org: str, namespace: str, names: list[str]) -> list[str]:
        return [namespace, *names]

    async def grep_read(
        org: str, namespaces: Any, principals: Any, pattern: str, **kw: Any
    ) -> ContentGrep:
        afters.append(kw["after"])
        line = Found("docs", "notes/a.md", 2, "hello", (), (), "", "user_authored")
        return ContentGrep([line], GrepPlace(5, b"\x02" * 16, 2), 1, [])

    monkeypatch.setattr(content_ops, "readable_namespaces", readable)
    monkeypatch.setattr(shard_reads, "grep", grep_read)
    first = await content_ops.grep_documents(
        KnowledgeGrepInput(org="acme", namespace="docs", pattern="hello")
    )
    assert [(g.source_uri, g.line, g.text) for g in first.lines] == [("notes/a.md", 2, "hello")]
    assert first.truncated and first.next_cursor is not None
    again = KnowledgeGrepInput(
        org="acme", namespace="docs", pattern="hello", cursor=first.next_cursor
    )
    await content_ops.grep_documents(again)
    assert afters == [None, GrepPlace(5, b"\x02" * 16, 2)]


async def test_search_serves_a_content_search_and_names_known_as_of(
    reader: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: dict[str, Any] = {}

    async def search(org: str, namespaces: Any, query: str, principals: Any, **kw: Any) -> Any:
        asked.update(kw, namespaces=list(namespaces))
        hit = content_search.ContentHit("docs", "notes/a.md", "A", ("x",), 7, 0, "hi", 0.5, 1, None)
        return content_search.ContentAnswer([hit], [], 1, 1)

    monkeypatch.setattr(content_search, "search", search)
    sent = KnowledgeSearchInput(
        org="acme", namespace="docs", query="hi", top_k=3, search_mode="semantic", known_as_of=AT
    )
    out = await content_ops.search(sent, ["docs", "more"])
    assert asked["namespaces"] == ["docs", "more"] and asked["limit"] == 3
    assert asked["lexical_weight"] == 0.0
    assert [(h.source_uri, h.chunk_idx, h.content, h.doc_version) for h in out.results] == [
        ("notes/a.md", 0, "hi", 7)
    ]
    assert [(a.field, a.reason) for a in out.applied] == [("known_as_of", "current_passages")]
    assert out.coverage is not None and out.coverage.complete


async def test_a_lexical_only_search_is_refused_before_any_read(
    reader: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = KnowledgeSearchInput(org="acme", namespace="docs", query="hi", search_mode="lexical")
    with pytest.raises(ValidationError, match="search_mode"):
        await content_ops.search(sent, ["docs"])
    assert reader == []


async def test_outline_groups_the_segments_chunks_into_sections(
    reader: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def outline(*_: Any, **__: Any) -> ContentOutlineRead:
        chunks = [
            OutlineChunk(0, "intro", ("Intro",), 0, ""),
            OutlineChunk(1, "secret", ("Body",), 6, "hidden by the original"),
        ]
        return ContentOutlineRead(ContentOutline("A", "user_authored", chunks, 1), [])

    monkeypatch.setattr(shard_reads, "outline", outline)
    sent = KnowledgeOutlineInput(org="acme", namespace="docs", source_uri="notes/a.md")
    out = await content_ops.outline(sent)
    assert out.found and out.chunk_count == 2 and out.hidden_omitted == 1
    assert [s.path for s in out.sections] == [["Intro"], ["Body"]]


# -- the writes ---------------------------------------------------------------------------


def _row(uri: str, **changes: Any) -> dict[str, Any]:
    row = {"org": "acme", "namespace": "docs", "source_uri": uri, "content": "hello"}
    row.update(superseded_at=None, content_sha256="ab" * 32)
    return row | changes


async def test_a_commit_refuses_what_the_suites_did_not_admit_and_an_uncut_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[Any] = []

    async def commit(rows: Any, **kw: Any) -> None:
        sent.append((rows, kw))

    monkeypatch.setattr(content_documents, "commit", commit)
    none = DocumentAdmission("acme", "docs")
    with pytest.raises(BackendUnavailableError):
        await content_ops.commit([_row("a.md")], admission=none, over={}, texts={})
    admitted = DocumentAdmission("acme", "docs", frozenset({("a.md", "ab" * 32)}))
    with pytest.raises(ValueError, match="no cut"):
        await content_ops.commit([_row("a.md")], admission=admitted, over={}, texts={})
    text = content_documents.Text([])
    tombstone = _row("b.md", superseded_at=AT)
    assert (
        await content_ops.commit(
            [_row("a.md"), tombstone], admission=admitted, over={"b.md": 4}, texts={"a.md": text}
        )
        == 2
    )
    assert sent == [
        (
            [_row("a.md"), tombstone],
            {"over": {"b.md": 4}, "texts": {"a.md": text}, "built_from": ()},
        )
    ]


# -- the routing --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "handler, route, sent",
    [
        (
            document_reads.handle_knowledge_get,
            "get",
            KnowledgeGetInput(org="acme", namespace="docs", source_uri="a.md"),
        ),
        (
            document_reads.handle_knowledge_list,
            "list_documents",
            KnowledgeListInput(org="acme", namespace="docs"),
        ),
        (
            document_reads.handle_knowledge_outline,
            "outline",
            KnowledgeOutlineInput(org="acme", namespace="docs", source_uri="a.md"),
        ),
        (
            grep.handle_knowledge_grep,
            "grep_documents",
            KnowledgeGrepInput(org="acme", namespace="docs", pattern="x"),
        ),
    ],
)
async def test_postgres_mode_routes_each_read_to_the_shards(
    monkeypatch: pytest.MonkeyPatch, handler: Any, route: str, sent: Any
) -> None:
    answered = object()

    async def served(*_: Any, **__: Any) -> object:
        return answered

    async def unmasked(*_: Any) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(content_ops, route, served)
    monkeypatch.setattr(field_masking, "mask_list", unmasked)
    assert await handler(sent) is answered


async def test_postgres_mode_routes_a_search_over_its_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.auth.fanout import AudienceCut, Split

    answered: list[Any] = []

    async def scope(input: Any) -> tuple[Split, AudienceCut]:
        return Split(["docs", "more"], ["cut"]), AudienceCut()

    async def search(input: Any, namespaces: Any) -> Any:
        answered.append(namespaces)
        return "answer"

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(knowledge_search, "_search_scope", scope)
    monkeypatch.setattr(content_ops, "search", search)
    sent = KnowledgeSearchInput(org="acme", namespace="docs", query="hi")
    assert await knowledge_search.handle_knowledge_search(sent) == "answer"
    assert answered == [["docs", "more"]]


def test_clickhouse_only_never_imports_the_content_ops() -> None:
    """The handlers import it inside their Postgres-mode branch alone."""
    for name in ("document_reads", "grep", "knowledge_search", "writes"):
        tree = ast.parse((ROOT / f"server/knowledge/app/{name}.py").read_text())
        top = [n for n in tree.body if isinstance(n, ast.ImportFrom)]
        assert not any(
            "content_ops" in {a.name for a in n.names} or n.module == content_ops.__name__
            for n in top
        ), name
