"""A repository's documents live in its docs namespace — the
trunk branch's code namespace — carry the repository's access, and are
read where agents work: loom_search under a code scope merges them into its
knowledge section, and the orientation context pack names them. Every read
passes the gate for the caller first; any failure answers nothing."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

import server.code.app.repo_scope as repo_scope
import server.knowledge.app.repo_docs as rd
from server.code.domain.index import repos
from server.code.domain.scope import reset_code_scope, set_code_scope
from server.core.evidence import hit_ref
from server.knowledge.api.models_knowledge import (
    KnowledgeSearchInput,
    KnowledgeSearchOutput,
    _SearchHit,
)
from server.knowledge.app import hit_copies
from server.observability import degradations

ORG = "acme"


def _cfg(ns: str, repo: str, branch: str) -> Any:
    return SimpleNamespace(org=ORG, namespace=ns, repo=repo, git_remote="", git_branch=branch)


def _docs_namespace(repo: str) -> str:
    """The first of the members of a repository of one remote: the namespace its documents
    live in."""
    return repos.repo_members(ORG, repo)[0].namespace


ENTRIES = [
    _cfg("code-kj-26-7", "Acme/kj", "26.7"),
    _cfg("code-kj-26-10", "Acme/kj", "26.10"),
    _cfg("code-kj", "Acme/kj", "master"),
    _cfg("code-w-dev", "Acme/w", "dev"),
    _cfg("code-w-26-1", "Acme/w", "26.1"),
    _cfg("code-z-b", "Acme/z", "beta"),
    _cfg("code-z-a", "Acme/z", "alpha"),
]


def _hit(uri: str, score: float, ns: str = "", chunk: int = 0) -> _SearchHit:
    return _SearchHit(
        source_uri=uri,
        chunk_idx=chunk,
        content=uri,
        tags=[],
        distance=1 - score,
        similarity=score,
        namespace=ns,
        score=score,
    )


@pytest.fixture(autouse=True)
def _resolved_searches(monkeypatch):
    from server.knowledge.app import knowledge_search, source_access

    async def resolve(inp, *, scope=None):
        return knowledge_search.SearchRequest(inp.model_copy(deep=True), (inp.namespace,), ())

    async def prepare(org, namespaces):
        return source_access.ReadPlan(org)

    async def run(request, plan):
        out = await knowledge_search.handle_knowledge_search(request.input)
        return knowledge_search.CheckedSearch(out, None, SimpleNamespace(marked=False), [], 0)

    monkeypatch.setattr(knowledge_search, "resolve_search", resolve)
    monkeypatch.setattr(knowledge_search, "run_checked_search", run)
    monkeypatch.setattr(source_access, "prepare", prepare)


@pytest.fixture(autouse=True)
def _repos(monkeypatch):
    monkeypatch.setattr(repos, "configured_repos", lambda: list(ENTRIES))
    rd.reset_cache_for_tests()
    yield
    rd.reset_cache_for_tests()


def test_the_docs_namespace_is_the_trunk_branchs_the_page_order() -> None:
    assert _docs_namespace("Acme/kj") == "code-kj"  # master first
    assert _docs_namespace("Acme/w") == "code-w-26-1"  # then release branches, newest first
    assert _docs_namespace("Acme/z") == "code-z-a"  # then by name
    # every branch of a repository reads one namespace, its trunk's
    trunk = repo_scope.trunk_namespace_of(ORG, "code-kj-26-7")
    assert trunk == "code-kj"
    assert repo_scope.trunk_namespace_of(ORG, "memory-ns") == ""
    ENTRIES.append(_cfg("code-kj-27-1", "Acme/kj", "27.1"))
    try:
        assert _docs_namespace("Acme/kj") == "code-kj"
        assert repos._trunk_rank("26.10") < repos._trunk_rank("26.7")  # numeric, not lexical
    finally:
        ENTRIES.pop()


def _gate(allowed: set[str]):
    async def row_reach(org, ns, role):
        return ns in allowed

    return row_reach


def _search(
    results_by_ns: dict[str, list[_SearchHit]], calls: list[str] | None = None, delay: float = 0.0
):
    async def handle_knowledge_search(inp: KnowledgeSearchInput) -> KnowledgeSearchOutput:
        if calls is not None:
            calls.append(f"{inp.namespace}:{inp.namespace_scope}")
        if delay:
            await asyncio.sleep(delay)
        return KnowledgeSearchOutput(
            results=list(results_by_ns.get(inp.namespace, [])), embedding_model="fake"
        )

    return handle_knowledge_search


BASE = KnowledgeSearchInput(org=ORG, namespace="me", query="how does the kj cache evict", top_k=3)


@pytest.mark.asyncio
async def test_under_a_code_scope_the_repositorys_docs_join_the_knowledge_section(
    monkeypatch,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        "server.knowledge.app.knowledge_search.handle_knowledge_search",
        _search(
            {
                "me": [_hit("notes://a", 0.5, "me"), _hit("notes://b", 0.2, "me")],
                "code-kj": [_hit("doc://eviction", 0.9), _hit("doc://intro", 0.1)],
            },
            calls,
        ),
    )
    monkeypatch.setattr("server.code.app.repo_scope.row_reach", _gate({"code-kj"}))
    tok = set_code_scope(f"{ORG}/code-kj-26-7")
    try:
        repo_ns = await repo_scope.repo_namespace_in_scope(ORG)  # every branch reads the trunk
    finally:
        reset_code_scope(tok)
    # a release branch's scope resolves to its repository's trunk
    assert repo_ns == "code-kj"
    out = await rd.knowledge_with_repo_docs(BASE, repo_namespace=repo_ns)
    assert [(h.source_uri, h.namespace) for h in out.results] == [
        ("doc://eviction", "code-kj"),
        ("notes://a", "me"),
        ("notes://b", "me"),
    ]  # one list, by score, top_k kept; a repo hit is labelled with its namespace
    assert sorted(calls) == ["code-kj:this", "me:all_mine"]


@pytest.mark.asyncio
async def test_the_knowledge_leg_reads_only_the_namespace_the_gate_resolved(
    monkeypatch,
) -> None:
    base_only = {"me": [_hit("notes://a", 0.5, "me")], "code-kj": [_hit("doc://secret", 0.99)]}
    calls: list[str] = []
    monkeypatch.setattr(
        "server.knowledge.app.knowledge_search.handle_knowledge_search", _search(base_only, calls)
    )

    async def never(*a, **k):
        raise AssertionError("the leg must not run a gate of its own")

    monkeypatch.setattr("server.code.app.repo_scope.row_reach", never)
    # the namespace the gate admitted is read as given
    out = await rd.knowledge_with_repo_docs(BASE, repo_namespace="code-kj")
    assert [h.source_uri for h in out.results] == ["doc://secret", "notes://a"]
    assert sorted(calls) == ["code-kj:this", "me:all_mine"]
    # the gate refused (or there is no scope): the base search alone, even under a scope
    calls.clear()
    tok = set_code_scope(f"{ORG}/code-kj")
    try:
        out = await rd.knowledge_with_repo_docs(BASE, repo_namespace="")
    finally:
        reset_code_scope(tok)
    assert [h.source_uri for h in out.results] == ["notes://a"]
    assert calls == ["me:all_mine"]


@pytest.mark.asyncio
async def test_the_gate_admits_only_a_readable_repository_in_the_callers_org(
    monkeypatch,
) -> None:
    async def scoped(scope: str | None) -> str:
        tok = set_code_scope(scope)
        try:
            return await repo_scope.repo_namespace_in_scope(ORG)
        finally:
            reset_code_scope(tok)

    monkeypatch.setattr("server.code.app.repo_scope.row_reach", _gate({"code-kj"}))
    assert await scoped(f"{ORG}/code-kj-26-7") == "code-kj"
    assert await scoped(None) == ""  # not a coding checkout
    assert await scoped("other/code-kj") == ""  # another org's repository
    assert await scoped(f"{ORG}/memory-ns") == ""  # not a repository index
    monkeypatch.setattr("server.code.app.repo_scope.row_reach", _gate(set()))
    assert await scoped(f"{ORG}/code-kj") == ""  # refused: a restricted repository stays its own

    async def boom(*a, **k):
        raise RuntimeError("grants read failed")

    monkeypatch.setattr("server.code.app.repo_scope.row_reach", boom)
    assert await scoped(f"{ORG}/code-kj") == ""  # the check fails: closed

    async def unverified(*a, **k):
        return None

    # the grant read failed: closed, and the dropped legs are noted without the namespace
    monkeypatch.setattr("server.code.app.repo_scope.row_reach", unverified)
    degradations.begin()
    assert await scoped(f"{ORG}/code-kj") == ""
    assert degradations.current() == ["identity: repo_gate_unverified"]

    def unread(*a, **k):
        raise repos.RegistryUnread("registry not read yet")

    # the registry is not read yet: closed, and the dropped legs are noted too
    monkeypatch.setattr("server.code.app.repo_scope.trunk_namespace_of", unread)
    degradations.begin()
    assert await scoped(f"{ORG}/code-kj") == ""
    assert degradations.current() == [
        "identity: repo_registry_unread (BACKEND_UNAVAILABLE: registry not read yet)"
    ]


@pytest.mark.asyncio
async def test_a_slow_repository_search_answers_nothing(monkeypatch) -> None:
    base_only = {"code-kj": [_hit("doc://secret", 0.99)]}
    monkeypatch.setattr(
        "server.knowledge.app.knowledge_search.handle_knowledge_search",
        _search(base_only, delay=0.05),
    )
    monkeypatch.setattr(rd.settings, "knowledge_repo_docs_timeout_s", 0.01)
    out = await rd.knowledge_with_repo_docs(BASE, repo_namespace="code-kj")
    assert out.results == []


def test_a_hit_both_legs_return_is_listed_once() -> None:
    a = _hit("doc://x", 0.8, "code-kj")
    b = _hit("doc://x", 0.7, "code-kj")
    c = _hit("doc://x", 0.6, "code-kj", chunk=1)
    assert [(h.source_uri, h.chunk_idx, h.score) for h in rd.merge_hits([b], [a, c])] == [
        ("doc://x", 0, 0.8),
        ("doc://x", 1, 0.6),
    ]


def test_the_pack_section_names_each_doc_within_its_budget() -> None:
    docs = [
        {
            "source_uri": f"doc://{i}",
            "title": f"Doc {i}",
            "description": "why the cache evicts\nearly",
        }
        for i in range(30)
    ]
    text = rd.docs_section("code-kj", docs, 120)
    assert text.startswith(
        "## Repository docs (code-kj)\nRead one with knowledge.get(namespace='code-kj'"
    )
    assert "- Doc 0 — doc://0: why the cache evicts early" in text
    assert text.splitlines()[-1].startswith("- … ") and "more (knowledge.list on code-kj)" in text
    assert len(text) <= 120 * 4 + 80
    assert rd.docs_section("code-kj", [], 300) == "" and rd.docs_section("", docs, 300) == ""


@pytest.mark.asyncio
async def test_the_orientation_pack_appends_the_docs_and_caches_the_listing(monkeypatch) -> None:
    from server.code.app import context as cc
    from server.knowledge.app import document_reads, source_access

    listed: list[str] = []

    async def resolve(inp, *, scope=None):
        return document_reads.ListRequest(inp, (inp.namespace,), None)

    async def prepare(org, namespaces):
        assert namespaces == ["code-kj"]
        return source_access.ReadPlan(org)

    async def run(request, plan, *, living):
        listed.append(request.input.namespace)
        assert plan.org == ORG and not plan.marked
        assert not living  # the docs section serves no marks: none are read
        return SimpleNamespace(
            output=SimpleNamespace(
                rows=[
                    SimpleNamespace(
                        source_uri="doc://runbook", title="On-call runbook", description=""
                    )
                ]
            ),
            marked=False,
            lost=False,
            proofs=None,
        )

    monkeypatch.setattr(document_reads, "resolve_list", resolve)
    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(document_reads, "run_checked_list", run)
    monkeypatch.setattr("server.code.app.repo_scope.row_reach", _gate({"code-kj"}))
    out = await cc._with_repo_docs(ORG, "code-kj-26-7", "# map", 2500)
    assert out.startswith("# map\n\n## Repository docs (code-kj)")
    assert "- On-call runbook — doc://runbook" in out
    await cc._with_repo_docs(ORG, "code-kj", "# map", 2500)
    assert listed == ["code-kj"]  # one listing per minute per docs namespace
    # a map that already fills the budget gets nothing added, and no read
    assert await cc._with_repo_docs(ORG, "code-kj", "x" * 4 * 2490, 2500) == "x" * 4 * 2490
    # a caller the gate refuses reads no listing, cached or not
    monkeypatch.setattr("server.code.app.repo_scope.row_reach", _gate(set()))
    assert await cc._with_repo_docs(ORG, "code-kj", "# map", 2500) == "# map"


@pytest.mark.asyncio
async def test_the_repository_leg_never_reranks_and_a_reranked_answer_keeps_its_order(
    monkeypatch,
) -> None:
    """The repository leg runs under a short timeout a reranker's model call would
    outlast; a reranked base answer keeps its order, the repository's hits after it."""
    seen: list[str] = []

    async def handle_knowledge_search(inp: KnowledgeSearchInput) -> KnowledgeSearchOutput:
        seen.append(f"{inp.namespace}:{inp.rerank}")
        if inp.namespace == "code-kj":
            hits = [_hit("doc://repo", 0.9), _hit("n://b", 0.8, "me")]
            return KnowledgeSearchOutput(results=hits, embedding_model="fake")
        # the reranker put the lower-scored hit first
        hits = [_hit("n://b", 0.1, "me"), _hit("n://a", 0.5, "me")]
        return KnowledgeSearchOutput(results=hits, embedding_model="fake", reranked_by="builtin:x")

    monkeypatch.setattr(
        "server.knowledge.app.knowledge_search.handle_knowledge_search", handle_knowledge_search
    )
    out = await rd.knowledge_with_repo_docs(BASE, repo_namespace="code-kj")
    assert sorted(seen) == ["code-kj:none", "me:"]
    assert [h.source_uri for h in out.results] == ["n://b", "n://a", "doc://repo"]
    assert out.reranked_by == "builtin:x"


@pytest.mark.asyncio
async def test_a_reranked_page_admits_repository_hits_by_score_and_keeps_its_order(
    monkeypatch,
) -> None:
    """Which repository hits join is the fused-score rule of the unreranked merge; a
    reranked page keeps its own order for the rest and the admitted hits follow it."""

    async def handle_knowledge_search(inp: KnowledgeSearchInput) -> KnowledgeSearchOutput:
        if inp.namespace == "code-kj":
            # one strong repository hit, two weak ones
            hits = [_hit("doc://strong", 0.9), _hit("doc://weak1", 0.05), _hit("doc://weak2", 0.04)]
            return KnowledgeSearchOutput(results=hits, embedding_model="fake")
        # reranked: fused scores 0.2-0.5, in the reranker's order
        hits = [
            _hit(f"n://{c}", s, "me") for c, s in zip("xyzw", (0.2, 0.5, 0.3, 0.4), strict=True)
        ]
        return KnowledgeSearchOutput(results=hits, embedding_model="fake", reranked_by="builtin:x")

    monkeypatch.setattr(
        "server.knowledge.app.knowledge_search.handle_knowledge_search", handle_knowledge_search
    )
    page = BASE.model_copy(update={"top_k": 4})
    out = await rd.knowledge_with_repo_docs(page, repo_namespace="code-kj")
    # only the strong repository hit beats a base hit; the reranked head keeps its order
    assert [h.source_uri for h in out.results] == ["n://x", "n://y", "n://z", "doc://strong"]


@pytest.mark.asyncio
async def test_the_repositorys_document_list_leaves_file_documents_out(monkeypatch) -> None:
    """The repository's listing asks `knowledge.list` to leave out the documents the
    ingest pass made from the repository's files, so the orientation pack names the
    attached documents only. Fails when the listing sends no `tags_none`, or another
    tag than the one the pass writes."""
    from server.code.domain.index.repo_documents import KIND_TAG
    from server.knowledge.app import document_reads, source_access

    stored = [
        SimpleNamespace(source_uri="doc://runbook", title="Runbook", description="", tags=[]),
        SimpleNamespace(
            source_uri="repo-doc:r1:README.md",
            title="Readme",
            description="",
            tags=[KIND_TAG, "repo:r1"],
        ),
    ]
    asked: list[list[str]] = []

    async def resolve(inp, *, scope=None):
        return document_reads.ListRequest(inp, (inp.namespace,), None)

    async def prepare(org, namespaces):
        return source_access.ReadPlan(org)

    async def run(request, plan, *, living):
        left_out = set(request.input.tags_none)
        asked.append(list(request.input.tags_none))
        rows = [doc for doc in stored if left_out.isdisjoint(doc.tags)]
        return SimpleNamespace(
            output=SimpleNamespace(rows=rows), marked=False, lost=False, proofs=None
        )

    monkeypatch.setattr(document_reads, "resolve_list", resolve)
    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(document_reads, "run_checked_list", run)
    monkeypatch.setattr("server.code.app.repo_scope.row_reach", _gate({"code-kj"}))
    listing = await rd.list_repo_docs(ORG, "code-kj-26-7")
    assert asked == [["source-kind:repo_file"]]
    assert (listing.namespace, [doc["source_uri"] for doc in listing.docs]) == (
        "code-kj",
        ["doc://runbook"],
    )


async def test_a_reader_the_label_scope_narrows_is_never_served_another_readers_listing(
    monkeypatch,
) -> None:
    """The listing is kept per namespace for every reader, so only a reader under the plain
    filter reads or fills the cache. Fails when a reader who does not hold a lapsed removal
    entry is served the hidden document from the listing a holder filled, or a holder is
    served the short listing a narrowed reader filled."""
    from server.core import label_scope
    from server.core.label_scope import LabelScope
    from server.knowledge.app import document_reads, source_access

    entry = "r#0:default_label"
    stored = [
        {"namespace": "code-kj", "source_uri": "doc://runbook", "reach_removed": []},
        {"namespace": "code-kj", "source_uri": "doc://plan", "reach_removed": [entry]},
    ]
    narrowed, reads = False, 0

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={"code-kj": (entry,)} if narrowed else {})

    async def resolve(inp, *, scope=None):
        return document_reads.ListRequest(inp, (inp.namespace,), None)

    async def prepare(org, namespaces):
        return source_access.ReadPlan(org)

    async def run(request, plan, *, living):
        # The converted read: the request's label condition over the stored rows.
        nonlocal reads
        reads += 1
        scope = await label_scope.scope(ORG, request.namespaces)
        rows = [
            SimpleNamespace(source_uri=doc["source_uri"], title="", description="")
            for doc in stored
            if label_scope.admits(doc, scope)
        ]
        return SimpleNamespace(
            output=SimpleNamespace(rows=rows), marked=False, lost=False, proofs=None
        )

    label_scope.install(loader)
    monkeypatch.setattr(document_reads, "resolve_list", resolve)
    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(document_reads, "run_checked_list", run)
    monkeypatch.setattr("server.code.app.repo_scope.row_reach", _gate({"code-kj"}))

    async def listed() -> list[str]:
        return [doc["source_uri"] for doc in (await rd.list_repo_docs(ORG, "code-kj")).docs]

    every, visible = ["doc://runbook", "doc://plan"], ["doc://runbook"]
    assert await listed() == every  # a holder fills the cache
    narrowed = True
    assert [await listed(), await listed()] == [visible, visible]
    narrowed = False
    assert await listed() == every
    assert reads == 3  # the narrowed reader read the store both times; the holder once
    rd.reset_cache_for_tests()
    narrowed = True
    assert await listed() == visible
    narrowed = False
    assert await listed() == every
    assert reads == 5


@pytest.mark.asyncio
async def test_a_search_under_the_repository_still_finds_a_file_document(monkeypatch) -> None:
    """The search under a repository's scope carries no tag filter, so a document made
    from one of the repository's files is found beside the base hits. Fails when the
    repository leg is narrowed as the repository's listing is."""
    from server.code.domain.index.repo_documents import KIND_TAG

    file_hit = _hit("repo-doc:r1:docs/runbook.md", 0.9).model_copy(
        update={"tags": [KIND_TAG, "repo:r1"]}
    )
    legs: dict[str, KnowledgeSearchInput] = {}

    async def handle_knowledge_search(inp: KnowledgeSearchInput) -> KnowledgeSearchOutput:
        legs[inp.namespace] = inp
        hits = [file_hit] if inp.namespace == "code-kj" else [_hit("notes://a", 0.5, "me")]
        return KnowledgeSearchOutput(results=hits, embedding_model="fake")

    monkeypatch.setattr(
        "server.knowledge.app.knowledge_search.handle_knowledge_search", handle_knowledge_search
    )
    out = await rd.knowledge_with_repo_docs(BASE, repo_namespace="code-kj")
    assert [(h.source_uri, h.namespace) for h in out.results] == [
        ("repo-doc:r1:docs/runbook.md", "code-kj"),
        ("notes://a", "me"),
    ]
    assert out.results[0].tags == [KIND_TAG, "repo:r1"]
    assert (legs["code-kj"].tags, legs["code-kj"].tags_every) == ([], False)


def _passage(uri: str, text: str, score: float, ns: str, chunk: int = 0) -> _SearchHit:
    """A hit of `text` with the ref a search gives it."""
    hit = _hit(uri, score, ns, chunk)
    hit.content, hit.ref = text, hit_ref(ns, uri, chunk, 1)
    return hit


def _serving(
    results_by_ns: dict[str, list[_SearchHit]], answers: list[KnowledgeSearchOutput]
) -> Any:
    """A search that serves its namespace's hits as a render does (`hit_copies.serve`),
    with what its seen hits share with their copies, each answer listed in `answers`."""

    async def handle_knowledge_search(inp: KnowledgeSearchInput) -> KnowledgeSearchOutput:
        hits = [hit.model_copy() for hit in results_by_ns.get(inp.namespace, [])]
        seen = hit_copies.seen_copies(inp, hits)
        served = hit_copies.serve(inp, hits, seen=seen, replaced={}, lifecycles=None)
        answers.append(KnowledgeSearchOutput(results=served[: inp.top_k], embedding_model="fake"))
        answers[-1]._seen_copies = seen
        return answers[-1]

    return handle_knowledge_search


@pytest.mark.asyncio
async def test_the_repositorys_documents_leave_out_what_the_caller_has_seen(
    monkeypatch,
) -> None:
    """Fails when the repository's search is run without the request's `exclude`: a
    repository document the caller has already read comes back in the merged answer."""
    seen = _passage("doc://seen", "Seen.", 0.9, "code-kj")
    hits = {
        "me": [_passage("notes://a", "A.", 0.5, "me")],
        "code-kj": [seen, _passage("doc://new", "New.", 0.8, "code-kj")],
    }
    monkeypatch.setattr(
        "server.knowledge.app.knowledge_search.handle_knowledge_search", _serving(hits, [])
    )
    asked = BASE.model_copy(update={"exclude": [seen.ref]})
    out = await rd.knowledge_with_repo_docs(asked, repo_namespace="code-kj")
    assert [h.source_uri for h in out.results] == ["doc://new", "notes://a"]


@pytest.mark.asyncio
async def test_a_copy_of_a_seen_document_the_other_search_found_is_not_served(
    monkeypatch,
) -> None:
    """Fails when, with `dedupe`, a hit of one search holding the text of a hit the other
    search left out as seen is served: a caller who read one copy is served another."""
    seen = _passage("doc://seen", "Deploys run on Tuesdays.", 0.9, "code-kj")
    hits = {
        "me": [
            _passage("notes://copy", "Deploys run on Tuesdays.", 0.5, "me"),
            _passage("notes://a", "A.", 0.4, "me"),
        ],
        "code-kj": [seen, _passage("doc://new", "New.", 0.8, "code-kj")],
    }
    monkeypatch.setattr(
        "server.knowledge.app.knowledge_search.handle_knowledge_search", _serving(hits, [])
    )
    asked = BASE.model_copy(update={"exclude": [seen.ref], "dedupe": True})
    out = await rd.knowledge_with_repo_docs(asked, repo_namespace="code-kj")
    assert [h.source_uri for h in out.results] == ["doc://new", "notes://a"]
    # Without `dedupe` only the seen ref is left out.
    asked = BASE.model_copy(update={"exclude": [seen.ref]})
    out = await rd.knowledge_with_repo_docs(asked, repo_namespace="code-kj")
    assert [h.source_uri for h in out.results] == ["doc://new", "notes://copy", "notes://a"]


def test_each_search_leaves_out_the_copies_of_what_the_other_saw() -> None:
    """Fails when a hit of one search holding the text of a hit only the other search
    left out as seen is served, or a hit not sharing it is left out."""
    seen_here = _passage("notes://seen", "Read here.", 0.9, "me")
    seen_there = _passage("doc://seen", "Read there.", 0.9, "code-kj")
    asked = BASE.model_copy(update={"dedupe": True, "exclude": [seen_here.ref, seen_there.ref]})
    base = KnowledgeSearchOutput(
        results=[
            _passage("notes://copy", "Read there.", 0.5, "me"),
            _passage("notes://a", "A.", 0.4, "me"),
        ],
        embedding_model="fake",
    )
    extra = [
        _passage("doc://copy", "Read here.", 0.8, "code-kj"),
        _passage("doc://b", "B.", 0.3, "code-kj"),
    ]
    out, sources = rd._merge_output(
        base,
        extra,
        asked,
        base_seen=hit_copies.seen_copies(asked, [seen_here]),
        extra_seen=hit_copies.seen_copies(asked, [seen_there]),
    )
    assert [h.source_uri for h in out.results] == ["notes://a", "doc://b"]
    assert [h.source_uri for h in sources] == ["notes://a", "doc://b"]


def test_a_merge_the_repository_adds_nothing_to_is_the_base_answer() -> None:
    """Fails when the base answer is copied, refolded and recounted though the repository
    search served nothing and saw nothing: the base search already left out the copies of
    its own seen hits, so nothing would change."""
    seen = _passage("notes://seen", "Read before.", 0.9, "me")
    asked = BASE.model_copy(update={"dedupe": True, "exclude": [seen.ref]})
    base = KnowledgeSearchOutput(
        results=[_passage("notes://a", "A.", 0.5, "me")], embedding_model="fake"
    )
    out, sources = rd._merge_output(
        base,
        [],
        asked,
        base_seen=hit_copies.seen_copies(asked, [seen]),
        extra_seen=frozenset(),
    )
    assert out is base and sources is base.results


@pytest.mark.asyncio
async def test_both_searches_fuse_the_one_rewrite_leg_the_request_resolved(monkeypatch) -> None:
    """The rewrite leg adds its term to the fused score of each hit it ranks, and the
    merge orders the two searches' hits by that score. Fails when the repository search
    runs without the leg the base search fused, so its hit falls below a base hit it
    outranks, when the request asks the model for its rewrite more than once, when the
    query is embedded after the model call rather than beside it, or once per search, or
    when the model call, which here outlasts the repository's deadline, counts against
    it."""
    from server.knowledge.app import knowledge_search, rewrite_leg

    resolved = rewrite_leg.Rewrite([0.5, 0.5], None)
    steps: list[str] = []
    model_asked = asyncio.Event()
    fused: dict[str, tuple[str, rewrite_leg.Rewrite | None, tuple[float, ...]]] = {}
    found = {"me": _hit("notes://a", 0.030, "me"), "code-kj": _hit("doc://repo", 0.031)}

    async def resolve(inp: KnowledgeSearchInput, **_kw: Any) -> rewrite_leg.Rewrite:
        steps.append(f"model {inp.namespace}")
        model_asked.set()
        await asyncio.sleep(0.2)
        steps.append("answered")
        return resolved

    async def embed(_embedder: Any, query: str, **_kw: Any) -> list[float]:
        await asyncio.wait_for(model_asked.wait(), 1)  # times out unless both run at once
        steps.append(f"embed {query}")
        return [0.25, 0.75]

    async def run(request: Any, plan: Any) -> knowledge_search.CheckedSearch:
        ns = request.input.namespace
        fused[ns] = (request.input.rewrite, request.rewrite, request.query_vec)
        term = 1 / 61 if request.rewrite is not None and request.rewrite.vec else 0.0
        hit = found[ns].model_copy(update={"score": found[ns].score + term})
        out = KnowledgeSearchOutput(results=[hit], embedding_model="fake")
        return knowledge_search.CheckedSearch(out, None, SimpleNamespace(marked=False), [], 0)

    monkeypatch.setattr(rewrite_leg, "resolve", resolve)
    monkeypatch.setattr(knowledge_search, "embed_query", embed)
    monkeypatch.setattr(knowledge_search, "run_checked_search", run)
    monkeypatch.setattr(rd.settings, "knowledge_repo_docs_timeout_s", 0.1)
    rewritten = BASE.model_copy(update={"rewrite": "on"})
    out = await rd.knowledge_with_repo_docs(rewritten, repo_namespace="code-kj")
    assert steps == ["model me", f"embed {BASE.query}", "answered"]
    assert fused == {
        "me": ("on", resolved, (0.25, 0.75)),
        "code-kj": ("on", resolved, (0.25, 0.75)),
    }
    assert [h.source_uri for h in out.results] == ["doc://repo", "notes://a"]


@pytest.mark.asyncio
async def test_an_embedding_that_fails_a_joined_search_cancels_its_rewrite(monkeypatch) -> None:
    """Fails when the rewrite's model call of a search joined to a repository's documents
    outlives the query embedding that failed the search, or a search runs without the
    query's vector."""
    from server.knowledge.app import knowledge_search, rewrite_leg

    started, cancelled = asyncio.Event(), asyncio.Event()

    async def resolve(_inp: KnowledgeSearchInput, **_kw: Any) -> rewrite_leg.Rewrite:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        raise AssertionError("unreachable")

    async def embed(_embedder: Any, _query: str, **_kw: Any) -> list[float]:
        await started.wait()
        raise RuntimeError("embedder down")

    async def run(_request: Any, _plan: Any) -> knowledge_search.CheckedSearch:
        raise AssertionError("a search whose query embedding failed runs no leg")

    monkeypatch.setattr(rewrite_leg, "resolve", resolve)
    monkeypatch.setattr(knowledge_search, "embed_query", embed)
    monkeypatch.setattr(knowledge_search, "run_checked_search", run)
    rewritten = BASE.model_copy(update={"rewrite": "on"})
    with pytest.raises(RuntimeError, match="embedder down"):
        await rd.knowledge_with_repo_docs(rewritten, repo_namespace="code-kj")
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_a_copy_one_search_finds_of_the_others_hit_folds_into_it(monkeypatch) -> None:
    """Fails when a repository copy of a base hit's text is served beside it rather than
    listed in its `alternates` with the copies it lists, when the page is not filled from
    past the cut, or when the merge changes the hits of either search's own answer."""
    base = _passage("notes://a", "Deploys run on Tuesdays.", 0.5, "me")
    base.authority = "primary"  # the higher grade keeps the base copy
    hits = {
        "me": [base, _passage("notes://b", "B.", 0.4, "me")],
        "code-kj": [
            _passage("doc://copy", "Deploys run on Tuesdays.", 0.9, "code-kj"),
            _passage("doc://copy", "Deploys  run on Tuesdays.", 0.85, "code-kj", chunk=4),
            _passage("doc://c", "C.", 0.3, "code-kj"),
        ],
    }
    answers: list[KnowledgeSearchOutput] = []
    monkeypatch.setattr(
        "server.knowledge.app.knowledge_search.handle_knowledge_search", _serving(hits, answers)
    )
    out = await rd.knowledge_with_repo_docs(
        BASE.model_copy(update={"dedupe": True}), repo_namespace="code-kj"
    )
    assert [(h.source_uri, h.similarity) for h in out.results] == [
        ("notes://a", 0.9),  # in the copy's place, with its ranking
        ("notes://b", 0.4),
        ("doc://c", 0.3),
    ]
    assert [(a.source_uri, a.why) for a in out.results[0].alternates] == [
        ("doc://copy", "same_text"),
        ("doc://copy", "same_text"),
    ]
    assert out.dedupe_collapsed == {"same_text": 2}
    # Each search's answer is as it served it: the next read of the merge starts from it.
    [own] = [a for a in answers if a.results and a.results[0].namespace == "me"]
    assert [(h.similarity, h.alternates) for h in own.results] == [(0.5, []), (0.4, [])]


@pytest.mark.asyncio
async def test_a_document_both_searches_find_is_served_once(monkeypatch) -> None:
    """Fails when, under `collapse_documents`, two passages of one document are served
    because each search found one of them."""
    hits = {
        "me": [
            _passage("doc://x", "Intro.", 0.5, "code-kj"),
            _passage("notes://a", "A.", 0.4, "me"),
        ],
        "code-kj": [_passage("doc://x", "Eviction.", 0.9, "code-kj", chunk=2)],
    }
    monkeypatch.setattr(
        "server.knowledge.app.knowledge_search.handle_knowledge_search", _serving(hits, [])
    )
    asked = BASE.model_copy(update={"collapse_documents": True})
    out = await rd.knowledge_with_repo_docs(asked, repo_namespace="code-kj")
    assert [(h.source_uri, h.chunk_idx, h.siblings_folded) for h in out.results] == [
        ("doc://x", 2, 1),
        ("notes://a", 0, 0),
    ]


def test_the_repository_search_takes_the_requests_exclude_and_fold_options() -> None:
    asked = BASE.model_copy(
        update={
            "exclude": ["doc:3f9a0c2e7b1d4a55c0e1f2a3"],
            "dedupe": True,
            "collapse_documents": True,
        }
    )
    repo = rd.repo_input(asked, "code-kj")
    assert (repo.exclude, repo.dedupe, repo.collapse_documents) == (
        ["doc:3f9a0c2e7b1d4a55c0e1f2a3"],
        True,
        True,
    )
