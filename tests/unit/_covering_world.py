"""A repository, its documents' anchors and the reads `knowledge.covering` makes, held in
memory: every store and app read of `server.knowledge.app.covering` answers from here and
records what it was asked."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, cast

import pytest

from server.code.app.repo_scope import Repository
from server.code.domain.anchor import Definition, names_symbol, path_matches
from server.knowledge.app import covering, marks_read
from server.knowledge.app.marks_read import DocumentMarks, PageMarks, ServedDocumentMarks
from server.knowledge.domain.anchor_check import CheckState
from server.knowledge.domain.mark_notes import ServedMark
from server.knowledge.store.documents import PageDocument
from server.knowledge.store.pg_documents import Serving

ORG = "acme"
RID = "0123456789"
TRUNK = "code-widgets"
SESSION = "team"
WIDGETS = Repository(repo_id=RID, name="acme/widgets", code_namespace=TRUNK)


def anchor_row(uri: str, **over: Any) -> dict[str, Any]:
    """A live symbol anchor of `uri`'s section `Billing` on `Invoice.total`."""
    row: dict[str, Any] = {
        "namespace": SESSION,
        "source_uri": uri,
        "section_key": "k1",
        "section_path": ["Billing"],
        "section_sha256": "b" * 64,
        "anchor_key": "a1",
        "channel": "frontmatter",
        "kind": "symbol",
        "declared": "#Invoice.total",
        "path": "src/billing/invoice.py",
        "qualified_name": "billing.invoice.Invoice.total",
        "start_line": 10,
        "end_line": 20,
        "state": "fresh",
        "glob_class": "",
        "glob_rank": 0,
        "tracks": 1,
        "cited_names": [],
    }
    return row | over


def page_document(uri: str, *, namespace: str = SESSION, **over: Any) -> PageDocument:
    doc = PageDocument(
        namespace=namespace,
        source_uri=uri,
        title=uri.rsplit("/", 1)[-1],
        source_link="",
        source_modified_at="",
        actor="human:dana",
        metadata="{}",
        version=1,
        content_sha256="c" * 64,
        tags=[],
        format="",
        source_class="asserted",
    )
    return cast(PageDocument, doc | over)


@dataclass
class World:
    repo: Repository | None = WIDGETS
    taken: list[str] = field(default_factory=list)
    take_up_error: Exception | None = None
    anchors: list[dict[str, Any]] = field(default_factory=list)
    documents: list[PageDocument] = field(default_factory=list)
    marks: dict[tuple[str, str], tuple[ServedMark, ...]] = field(default_factory=dict)
    deleted: set[tuple[str, str]] = field(default_factory=set)
    postgres: bool = False
    definitions: list[Definition] = field(default_factory=list)  # the index's, any order
    definitions_cut: bool = False  # a read held more rows than these collapse to
    unreadable: set[str] = field(default_factory=set)
    calls: list[tuple[str, Any]] = field(default_factory=list)

    def asked(self, name: str) -> list[Any]:
        return [args for called, args in self.calls if called == name]


def install(monkeypatch: pytest.MonkeyPatch, world: World) -> World:
    """Every read `covering` makes answers from `world`."""

    async def readable_repo(org: str, ref: str) -> Repository | None:
        world.calls.append(("repo", ref))
        return world.repo

    async def taken_up(org: str, home: str) -> list[str]:
        world.calls.append(("take_up", home))
        if world.take_up_error is not None:
            raise world.take_up_error
        return list(world.taken)

    async def readable(org: str, namespace: str, names: list[str]) -> list[str]:
        world.calls.append(("readable", list(names)))
        refused = [n for n in names if n in world.unreadable]
        if refused:
            from server.core.errors import AuthInsufficientError

            raise AuthInsufficientError(f"cannot read {refused[0]}")
        return [namespace, *names]

    async def candidates(org: str, cns: str, **kw: Any) -> list[dict[str, Any]]:
        world.calls.append(("candidates", kw))
        scope = set(kw["scope"])
        rows = [r for r in world.anchors if r["namespace"] in scope]
        return rows[: kw["limit"]]

    async def page_rows(org: str, keys: list[tuple[str, str]]) -> list[PageDocument]:
        world.calls.append(("page_rows", sorted(keys)))
        return [d for d in world.documents if (d["namespace"], d["source_uri"]) in set(keys)]

    async def marks_for(org: str, docs: list[tuple[str, str]]) -> PageMarks:
        world.calls.append(("marks_for", sorted(docs)))
        return PageMarks(
            org, {k: DocumentMarks(k, None, (), ()) for k in docs}, {}, {}, {RID: TRUNK}
        )

    def served(page: PageMarks) -> dict[tuple[str, str], ServedDocumentMarks]:
        """Every document of the page, as `marks_read.served` answers it."""
        return {k: ServedDocumentMarks(k, None, world.marks.get(k, ()), (), {}) for k in page.docs}

    async def check_states(org: str, repo_ids: list[str]) -> dict[str, CheckState]:
        return {
            rid: CheckState(
                repo_id=rid,
                code_namespace=TRUNK,
                state="checked",
                checked_commit="f" * 40,
                indexed_head="f" * 40,
            )
            for rid in repo_ids
        }

    async def serving(org: str, docs: list[tuple[str, str]]) -> dict[tuple[str, str], Serving]:
        world.calls.append(("serving", sorted(docs)))
        return {k: Serving(True, 2, None, None) for k in docs if k in world.deleted}

    async def definitions(
        org: str, ns: str, mention: str, *, file: str, limit: int
    ) -> tuple[list[Definition], bool]:
        """The statement's answer: the definitions `mention` names, of `file` unless it is
        '', in path order, cut to `limit`."""
        world.calls.append(("definitions", {"mention": mention, "file": file, "limit": limit}))
        named = sorted(
            (
                d
                for d in world.definitions
                if names_symbol(mention, d.qualified_name, d.path)
                and (not file or path_matches(d.path, file))
            ),
            key=lambda d: (d.path, d.qualified_name),
        )
        return named[:limit], world.definitions_cut or len(named) > limit

    monkeypatch.setattr(covering.code_readers, "readable_repo", readable_repo)
    monkeypatch.setattr(covering.namespace_membership, "taken_up_document_namespaces", taken_up)
    monkeypatch.setattr(covering, "readable_namespaces", readable)
    monkeypatch.setattr(covering.document_anchors, "covering_candidates", candidates)
    monkeypatch.setattr(covering, "page_rows", page_rows)
    monkeypatch.setattr(marks_read, "marks_for", marks_for)
    monkeypatch.setattr(marks_read, "served", served)
    monkeypatch.setattr(covering.check_state, "check_states", check_states)
    monkeypatch.setattr(covering.pg, "enabled", lambda: world.postgres)
    monkeypatch.setattr(covering.pg_documents, "serving", serving)
    monkeypatch.setattr(covering.memory_links, "symbol_definitions", definitions)
    return world


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return install(monkeypatch, World())
