"""A relevance search cut by its reply budget parks the hits it left out as references
and serves them on a later page: what a parked list holds, who may read it, how a page
cut again continues in it, and how a reader of another version answers it."""

from __future__ import annotations

import ast
import asyncio
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from server.auth.context import principal_of, set_current_auth
from server.auth.jwt import AuthInfo
from server.knowledge.api.models_knowledge import (
    KnowledgeSearchInput,
    KnowledgeSearchOutput,
    _SearchHit,
)
from server.knowledge.app import knowledge_search
from server.memory.api.models_loom_search import SearchInput, SearchOutput
from server.memory.api.models_search import _MemorySearchHit
from server.memory.app import search_pages
from server.memory.app.loom_search import parked, sections
from server.operations.base import Role

ROOT = Path(__file__).resolve().parents[2]
ORG, NS = "acme", "team"
# The keys that hold a hit's text or what it is about, which no parked ref may carry.
_TEXT_KEYS = {"content", "content_excerpt", "title", "snippet", "text", "said", "value"}


def _auth(subject: str = "alice", namespaces: tuple[str, ...] = (NS,)) -> AuthInfo:
    return AuthInfo(
        subject=subject,
        org=ORG,
        namespaces=namespaces,
        roles=(Role.VIEWER,),
        is_service_account=False,
    )


@pytest.fixture(autouse=True)
def _caller() -> Any:
    set_current_auth(_auth())
    yield
    set_current_auth(None)


@pytest.fixture
def parked_blobs(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The lists `park` stores, decoded, in place of the async insert."""
    stored: list[dict[str, Any]] = []

    async def store(ch: Any, **row: Any) -> str:
        stored.append({**row, "blob": json.loads(row["content"])})
        return search_pages.page_blob_key(row["content"])

    monkeypatch.setattr(search_pages, "store_page", store)
    monkeypatch.setattr(parked, "get_client", lambda: object())
    return stored


def _memory_hit(key: str, *, chunk: bool = False, identity: bool = True) -> _MemorySearchHit:
    hit = _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=f"what {key} says",
        distance=0.2,
        similarity=0.8,
        rank_score=0.8,
        namespace=NS,
        version=7,
        source="chunk" if chunk else "fact",
    )
    if identity:
        hit._row_identity = ("writer", "-", "-")
    if chunk:
        hit._row_chunk = ("doc://a", "c1", 3, "sha")
    hit._row_version = 7
    return hit


def _document(ref: str, uri: str) -> dict[str, Any]:
    return {
        "ref": ref,
        "source_uri": uri,
        "chunk_idx": 0,
        "content": "the private text of the passage",
        "title": "Quarterly plan",
        "namespace": NS,
        "similarity": 0.7,
    }


def _search_answer(memory: list[_MemorySearchHit]) -> SearchOutput:
    """A `search.query` answer of every parkable section, as its handler gives it."""
    out = SearchOutput.model_validate(
        {
            "memory": {"results": [h.model_dump(mode="json") for h in memory]},
            "knowledge": {
                "results": [_document("doc-ref-1", "doc://a"), _document("doc-ref-2", "doc://b")]
            },
            "conversations": {
                "results": [
                    {
                        "ref": "session:s1#3",
                        "thread_id": "s1",
                        "content_excerpt": "we moved the launch",
                        "title": "planning chat",
                        "namespace": "",
                        "match": "both",
                    }
                ]
            },
            "tracker": {
                "mode": "search",
                "results": [
                    {
                        "namespace": "tracker-acme",
                        "kind": "issue",
                        "number": 41,
                        "title": "the export crashes",
                        "url": "https://example.com/issues/41",
                    }
                ],
            },
        }
    )
    out._memory_hits = memory
    return out


def _note_documents() -> None:
    """The notes a knowledge render takes for the two document hits: the second a
    mirrored copy, whose stored row the dumped hit no longer names."""
    parked.note(
        "knowledge", "doc-ref-1", parked.chunk_ref(NS, "doc://a", 0, 2, 5, None, ["semantic"])
    )
    parked.note(
        "knowledge",
        "doc-ref-2",
        parked.chunk_ref(NS, "doc://b", 0, 3, 9, ("mirror-ns", "mirror://b"), ["lexical"]),
    )


async def test_a_parked_list_holds_addresses_and_no_text(
    parked_blobs: list[dict[str, Any]],
) -> None:
    """Every dropped hit parks as its address: a memory hit as the row a memory search
    page parks, a document by its chunk key (a mirrored copy with its stored row), a turn
    by its ref and a record by its number. None of them holds the hit's text."""
    memory = [_memory_hit("kept"), _memory_hit("chunk", chunk=True), _memory_hit("bare")]
    memory[2]._row_identity = None
    answer = _search_answer(memory)
    input = SearchInput(org=ORG, namespace=NS, query="launch plan", reply_chars=900)
    with parked.ref_book():
        _note_documents()
        call = await parked.park(
            op="search.query", auth=_auth(), input=input, result=answer, kept=1, dropped=6
        )
    assert call is not None and call.op == "search.query"
    [row] = parked_blobs
    blob = row["blob"]
    assert (row["org"], row["namespace"], row["summary"]) == (
        ORG,
        NS,
        "search parked references",
    )
    assert blob["v"] == parked.PAGE_VERSION_REFS and blob["op"] == "search.query"
    assert blob["principal"] == principal_of(_auth())
    assert [r["section"] for r in blob["refs"]] == [
        "memory",
        "memory",
        "knowledge",
        "knowledge",
        "conversations",
        "tracker",
    ]
    assert [r["rank"] for r in blob["refs"]] == [2, 3, 4, 5, 6, 7]
    # A memory ref is the row a memory search page parks, its identity and version kept.
    assert blob["refs"][0]["row"] == json.loads(json.dumps(search_pages.parked_row(memory[1])))
    assert blob["refs"][1]["row"] == json.loads(json.dumps(search_pages.parked_row(memory[2])))
    assert set(blob["refs"][0]) == {"section", "row", "rank"}
    first, mirrored = blob["refs"][2], blob["refs"][3]
    assert (first["uri"], first["chunk"], first["doc_version"]) == ("doc://a", 0, 2)
    assert "stored" not in first
    assert mirrored["stored"] == ["mirror-ns", "mirror://b"] and mirrored["revision"] == 9
    assert blob["refs"][4] == {
        "section": "conversations",
        "ns": NS,
        "item": "session:s1#3",
        "matched_by": ["both"],
        "rank": 6,
    }
    assert blob["refs"][5] == {
        "section": "tracker",
        "ns": "tracker-acme",
        "item": "41",
        "kind": "issue",
        "rank": 7,
    }
    for ref in blob["refs"][2:]:
        assert not _TEXT_KEYS & set(ref), ref
    assert "launch plan" not in json.dumps(blob["refs"])


async def test_a_page_names_its_list_and_what_validates_the_call(
    parked_blobs: list[dict[str, Any]],
) -> None:
    """The continuation names the page and what lets any build validate the call; the
    list keeps the call's arguments without the page and the budget."""
    input = SearchInput(
        org=ORG, namespace=NS, query="launch plan", reply_chars=900, tags=["plan"], top_k=7
    )
    with parked.ref_book():
        _note_documents()
        call = await parked.park(
            op="search.query",
            auth=_auth(),
            input=input,
            result=_search_answer([_memory_hit("a"), _memory_hit("b")]),
            kept=1,
            dropped=5,
        )
    assert call is not None
    handle = call.arguments["page"]
    assert call.arguments == {
        "page": handle,
        "org": ORG,
        "namespace": NS,
        "query": "launch plan",
        "reply_chars": 900,
    }
    blob_key = search_pages.page_blob_key(parked_blobs[0]["content"])
    assert search_pages.parse_handle(handle) == (blob_key, 0)
    args = parked_blobs[0]["blob"]["args"]
    assert "page" not in args and "reply_chars" not in args
    assert args["tags"] == ["plan"] and args["top_k"] == 7 and args["query"] == "launch plan"


async def test_with_no_ref_book_a_document_hit_parks_nothing(
    parked_blobs: list[dict[str, Any]],
) -> None:
    """A document hit parks only with the note its render took: without a bound book
    the note is dropped and the dumped hit is never read for an address."""
    parked.note("knowledge", "doc-ref-1", parked.chunk_ref(NS, "doc://a", 0, 2, 5, None, []))
    answer = KnowledgeSearchOutput(
        results=[
            _SearchHit(
                ref=f"doc-ref-{i}",
                source_uri=f"doc://{i}",
                chunk_idx=0,
                content="text",
                tags=[],
                distance=0.3,
                similarity=0.7,
                namespace=NS,
            )
            for i in (1, 2)
        ],
        embedding_model="m",
    )
    call = await parked.park(
        op="knowledge.search",
        auth=_auth(),
        input=KnowledgeSearchInput(org=ORG, namespace=NS, query="plan", reply_chars=500),
        result=answer,
        kept=1,
        dropped=1,
    )
    assert call is None and parked_blobs == []


async def test_an_answer_that_is_not_the_one_cut_parks_nothing(
    parked_blobs: list[dict[str, Any]],
) -> None:
    """A replayed answer, or counts that do not match the answer's items, park nothing."""
    input = SearchInput(org=ORG, namespace=NS, query="q", reply_chars=500)
    replayed = {"memory": {"results": [{"memory_key": "a"}, {"memory_key": "b"}]}}
    with parked.ref_book():
        for result, kept, dropped in ((replayed, 1, 1), (_search_answer([]), 1, 9)):
            call = await parked.park(
                op="search.query",
                auth=_auth(),
                input=input,
                result=result,
                kept=kept,
                dropped=dropped,
            )
            assert call is None
    assert parked_blobs == []


async def test_a_page_cut_again_continues_in_its_own_list(
    parked_blobs: list[dict[str, Any]],
) -> None:
    """A page that is cut again names the first ref it left out in the same list, and
    writes no list."""
    answer = KnowledgeSearchOutput(results=[], embedding_model="m")
    answer._parked_page = ("page/" + "a" * 20, [3, 4, 6, 9])
    input = KnowledgeSearchInput(org=ORG, namespace=NS, query="plan", page="p", reply_chars=500)
    call = await parked.park(
        op="knowledge.search", auth=_auth(), input=input, result=answer, kept=2, dropped=2
    )
    assert call is not None
    assert call.arguments["page"] == "page/" + "a" * 20 + "@6"
    assert parked_blobs == []
    done = await parked.park(
        op="knowledge.search", auth=_auth(), input=input, result=answer, kept=4, dropped=0
    )
    assert done is None


async def test_sections_run_as_child_tasks_note_into_the_one_book(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The book is bound once around the call: two sections, each run in its own task
    by `run_sections`, note into it, and the caller reads both notes after."""

    class _Noting:
        def __init__(self, name: str) -> None:
            self.name = name

        def applies(self, plan: Any) -> None:
            return None

        async def run(self, plan: Any) -> sections.SectionResult:
            await asyncio.sleep(0)
            parked.note("knowledge", self.name, parked.chunk_ref(NS, self.name, 0, 1, 1, None, []))
            return sections.SectionResult(self.name, {"results": []}, None)  # type: ignore[arg-type]

    monkeypatch.setattr(sections, "_SECTIONS", {n: _Noting(n) for n in ("one", "two")})

    class _NoDeadline:
        def left(self) -> float:
            return 30.0

    plan: Any = type("Plan", (), {"sections": frozenset({"one", "two"})})()
    with parked.ref_book() as book:
        await sections.run_sections(plan, _NoDeadline())
        assert set(book.notes) == {("knowledge", "one"), ("knowledge", "two")}
    # Outside the bound book a note is dropped.
    parked.note("knowledge", "three", parked.chunk_ref(NS, "three", 0, 1, 1, None, []))
    assert ("knowledge", "three") not in book.notes


def _page(principal: str, op: str = "knowledge.search", v: int = 3) -> Any:
    return (
        "page/" + "b" * 20,
        0,
        {"v": v, "op": op, "principal": principal, "args": {"org": ORG, "namespace": NS}},
    )


@pytest.mark.parametrize(
    "other",
    [
        _auth(subject="bob"),
        _auth(namespaces=(NS, "other")),
        AuthInfo(
            subject="alice",
            org=ORG,
            namespaces=(NS,),
            roles=(Role.VIEWER,),
            is_service_account=False,
            read_user_id="u-2",
        ),
    ],
)
async def test_a_page_parked_for_another_principal_answers_as_a_missing_one(
    monkeypatch: pytest.MonkeyPatch, other: AuthInfo
) -> None:
    """Another subject, another reach or another read scope gets the answer a missing
    page gets, byte for byte."""

    async def read(org: str, namespace: str, handle: str) -> Any:
        return found

    monkeypatch.setattr(parked, "read_page", read)
    input = KnowledgeSearchInput(org=ORG, namespace=NS, query="plan", page="page/x@0")
    found: Any = None
    missing = await knowledge_search.handle_knowledge_search(input)
    found = _page(principal_of(_auth()))
    set_current_auth(other)
    foreign = await knowledge_search.handle_knowledge_search(input)
    assert missing.model_dump(mode="json") == foreign.model_dump(mode="json")
    assert foreign.abstain_code == "page_expired" and foreign.results == []
    assert await parked.serve_page(op="knowledge.search", found=found) is None
    set_current_auth(_auth())
    # The same page of another op or another version is no page of this one either.
    assert await parked.serve_page(op="search.query", found=found) is None
    stale = _page(principal_of(_auth()), v=2)
    assert await parked.serve_page(op="knowledge.search", found=stale) is None


async def test_a_page_serves_each_section_and_counts_what_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each section's refs are read on their own; a section that raises counts its refs
    failed and the others are still served, each with its place in the list."""
    from server.observability import degradations

    async def serve(op: str, section: str, args: Any, blob: Any, refs: Any) -> Any:
        if section == "tracker":
            raise RuntimeError("tracker unreachable")
        served = [(i, {"key": ref["item"]}) for i, ref in refs if ref["item"] != "gone"]
        return served, len(refs) - len(served)

    noted: list[str] = []
    narrowed: list[tuple[str, list[str]]] = []

    async def narrow(org: str, namespaces: list[str]) -> None:
        narrowed.append((org, namespaces))

    monkeypatch.setattr(parked, "_serve_section", serve)
    monkeypatch.setattr(parked, "narrow_to", narrow)
    monkeypatch.setattr(
        degradations, "partial", lambda op, reason, *_a, **_k: noted.append(f"{op}:{reason}")
    )
    refs = [
        {"section": "conversations", "ns": NS, "item": "first"},
        {"section": "conversations", "ns": NS, "item": "kept"},
        {"section": "tracker", "ns": "tracker-acme", "item": "9"},
        {"section": "conversations", "ns": "other", "item": "gone"},
        {"section": "conversations", "ns": NS, "item": "last"},
    ]
    blob = {
        "v": 3,
        "op": "search.query",
        "principal": principal_of(_auth()),
        "args": {"org": ORG, "namespace": NS},
        "refs": refs,
    }
    answer = await parked.serve_page(op="search.query", found=("page/k", 1, blob))
    assert answer is not None
    assert answer.hits("conversations") == [{"key": "kept"}, {"key": "last"}]
    assert answer.at() == [1, 4]
    assert answer.failed == 2
    assert noted == ["search.query:page_section_unread"]
    assert narrowed == [(ORG, ["other", NS, "tracker-acme"])]


def test_a_page_with_every_hit_withheld_counts_them_and_is_no_expired_page() -> None:
    """A page whose every ref failed searched its leg and counts the refs withheld; the
    expired answer found no page at all."""
    answer = parked.PageAnswer("page/k", {"knowledge": []}, failed=3)
    cov = parked.page_coverage(answer, view="full")
    assert [(leg.leg, leg.state, leg.hits) for leg in cov.legs] == [("knowledge", "searched", 0)]
    assert cov.withheld == {"changed_since_page": 3} and cov.complete is False
    served = parked.page_coverage(
        parked.PageAnswer("page/k", {"memory": [(0, None)]}, 0), view="full"
    )
    assert served.complete is True and served.withheld == {}
    expired = parked.expired_coverage("knowledge", view="full")
    assert [(leg.leg, leg.state) for leg in expired.legs] == [("knowledge", "not_found")]
    assert expired.complete is False and expired.withheld == {}


async def test_a_reader_of_one_version_answers_another_as_missing() -> None:
    """A memory search's page reader, as a build that parks no reference list has it,
    answers a reference list as no page; a reader of reference lists answers a memory
    tail so; a reader of any version reads both."""

    class _CH:
        def __init__(self, blob: dict[str, Any]) -> None:
            self.blob = json.dumps(blob)

        async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
            return {"content": self.blob}

    tail = {"v": search_pages.PAGE_VERSION, "first_page_scope": [], "hits": []}
    refs = {"v": parked.PAGE_VERSION_REFS, "op": "search.query", "refs": []}
    where = {"org": ORG, "namespace": NS, "blob_key": "page/x"}
    assert await search_pages.load_page(_CH(refs), **where, version=2) is None
    assert await search_pages.load_page(_CH(tail), **where, version=3) is None
    assert await search_pages.load_page(_CH(refs), **where, version=None) == refs
    assert await search_pages.load_page(_CH(tail), **where, version=None) == tail
    handle = "page/" + "c" * 20 + "@0"
    assert await search_pages.read_parked(_CH(refs), ORG, NS, handle) is None
    found = await search_pages.read_page(_CH(refs), ORG, NS, handle, version=None)
    assert found is not None and found[2] == refs


def test_the_parker_reads_documents_through_the_knowledge_app_alone() -> None:
    """`parked` imports no knowledge store module: document refs are read through
    `parked_reads`, which takes the fresh search's statement scope."""
    tree = ast.parse((ROOT / "server/memory/app/loom_search/parked.py").read_text())
    imported = [
        node.module or ""
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
    ]
    assert not [m for m in imported if m.startswith("server.knowledge.store")]
    assert "server.knowledge.app" in imported  # `parked_reads`, imported where it is read


@pytest.mark.parametrize(
    "first",
    [
        "server.memory.app.loom_search.parked",
        "server.knowledge.app.knowledge_search",
        "server.knowledge.app.parked_reads",
    ],
)
def test_each_module_of_the_cycle_imports_first(first: str) -> None:
    """`parked` reads documents through `parked_reads`, which imports `knowledge_search`,
    which notes into `parked`: whichever a fresh interpreter imports first loads."""
    code = f"import sys; sys.path.insert(0, {str(ROOT)!r}); import {first}"
    done = subprocess.run(
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=300
    )
    assert done.returncode == 0, done.stderr[-2000:]
