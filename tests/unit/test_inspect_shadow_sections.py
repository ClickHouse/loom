"""knowledge.inspect's sections of a document stored in the derived shadow.

A labelled document is stored in its target's derived shadow, and so are its marks, its
parse record, its anchors and the links it declares. Each per-document section of the
report (the mark history and the row that words its notes, the links, the anchors and
the open marks) is read under the name that stores the row the report serves, so a
person's kept document and the shared one at its address each show their own, and a
caller whose labels do not admit the shadow's row is served the shared one and reads
every section as when the shadow holds nothing. A mark row holds no label column, and a
shadow address holds in turn documents of label sets a caller may not read, so a history
reads no episode of a shadow: a document stored there has its open marks alone, which
are its own, and keeps the episodes it left in the target when a write moved it from
there.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from typing import Any, cast

import pytest

from server.core import label_scope, naming
from server.knowledge.api.models_anchors import AnchorOut
from server.knowledge.app import anchor_views, document_rules, list_living, marks_read
from server.knowledge.app import inspect as ki
from server.knowledge.app.inspect_living import document_living
from server.knowledge.app.marks_read import DocumentMarks, PageMarks
from server.knowledge.domain.document_review import NO_RULES, ReviewRules
from server.knowledge.store import document_marks
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import inspect as store
from server.knowledge.store.documents import DocumentRow
from tests.unit.test_knowledge_inspect import (
    NEWEST,
    T1,
    Stubs,
    _inp,
    _shadow_sets,
    _stored,
)
from tests.unit.test_marks_read import _check, _mark, _read

SHADOW, URI = naming.shadow_of("ns"), "docs/k.md"
KEPT, SHARED = (SHADOW, URI), ("ns", URI)
Key = tuple[str, str]
# The keyed row read a history's notes are worded from, the marks read and the edges read,
# before a case replaces them.
GET_ONE = documents_repo.get_one
MARKS_FOR = marks_read.marks_for
PAGE_LINKS = marks_read.links_read.page_links


@pytest.fixture
def stubs(monkeypatch: pytest.MonkeyPatch) -> Stubs:
    return Stubs(monkeypatch)


def _row(namespace: str, version: int, *, label: int = 0, live: bool = True) -> dict[str, Any]:
    """A listed or asked-for document row stored under `namespace` at `URI`."""
    return {
        **NEWEST[0],
        "namespace": namespace,
        "source_uri": URI,
        "version": version,
        "label_set_id": label,
        "superseded_at": None if live else T1,
    }


def _anchor(key: str) -> AnchorOut:
    return AnchorOut(
        anchor_key=key,
        section="",
        section_key="",
        channel="inline",
        kind="symbol",
        declared="acme.billing.invoice",
        state="fresh",
        tracks=True,
    )


class _Sections:
    """The reads behind the per-document sections, each recorded: the marks (a history's,
    with the documents whose open marks alone it reads, and the open ones'), the row that
    words the history's notes, the pages built from the document, and the owner rows and
    anchors the open marks read. Each document holds one open mark, named after the name
    that stores it, and the anchors `anchors` names by namespace."""

    def __init__(self, stubs: Stubs, monkeypatch: pytest.MonkeyPatch) -> None:
        self.stubs = stubs
        self.one: list[dict[str, Any]] = []
        self.anchors: dict[str, list[AnchorOut]] = {}
        self.histories: list[tuple[list[Key], list[Key]]] = []
        self.opened: list[list[Key]] = []
        self.rows: list[Key] = []
        self.into: list[list[Key]] = []
        self.owners: list[list[Key]] = []
        self.anchors_read: list[tuple[str, list[str]]] = []
        # Columns every owner row carries beside its address.
        self.owner: dict[str, Any] = {}

        async def one_document(org: str, ns: str, uri: str) -> list[dict[str, Any]]:
            return self.one

        async def marks_for(
            org: str,
            keys: list[Key],
            *,
            tracking: bool = True,
            history: bool = False,
            replaced_by: bool = False,
            open_only: Any = (),
        ) -> PageMarks:
            if history:
                self.histories.append((sorted(keys), sorted(open_only)))
            else:
                self.opened.append(sorted(keys))
            docs = {
                k: DocumentMarks(k, None, (_read(_mark(mark_id=f"m-{k[0]}")),), ()) for k in keys
            }
            return PageMarks(org, docs, {"widgets": True}, {"r1": _check()}, {"r1": "widgets"})

        async def get_one(org: str, ns: str, uri: str, **_: Any) -> DocumentRow:
            self.rows.append((ns, uri))
            label = next((int(r["label_set_id"]) for r in self.one if r["namespace"] == ns), 0)
            return DocumentRow(
                org=org,
                namespace=ns,
                source_uri=uri,
                doc_id="d",
                content="x",
                version=6,
                ingested_at=T1,
                label_set_id=label,
            )

        async def derived_into(org: str, docs: Any) -> Any:
            self.into.append(sorted(docs))
            return {k: ([], False) for k in docs}

        async def owner_rows_at(org: str, keys: Any) -> list[dict[str, Any]]:
            self.owners.append(sorted(keys))
            row = {"superseded_at": None, "tags": [], "source_class": "", "protected_by": ""}
            return [{**row, **self.owner, "namespace": ns, "source_uri": uri} for ns, uri in keys]

        async def documents_served(org: str, ns: str, uris: Any) -> dict[str, list[AnchorOut]]:
            self.anchors_read.append((ns, sorted(uris)))
            return {u: self.anchors.get(ns, []) for u in uris}

        monkeypatch.setattr(store, "one_document", one_document)
        monkeypatch.setattr(ki.marks_read, "marks_for", marks_for)
        monkeypatch.setattr(ki.documents_repo, "get_one", get_one)
        monkeypatch.setattr(ki.links_read, "derived_into", derived_into)
        monkeypatch.setattr(ki.documents_repo, "owner_rows_at", owner_rows_at)
        monkeypatch.setattr(anchor_views, "documents_served", documents_served)
        monkeypatch.setattr(ki.inspect_living, "document_living", document_living)

    def links_read(self) -> list[list[Key]]:
        """The documents each read of declared edges named."""
        return [sorted(docs) for _org, docs, _kw in self.stubs.calls.get("page_links", [])]


@pytest.mark.asyncio
async def test_a_report_of_one_kept_document_reads_each_section_where_it_is_stored(
    stubs: Stubs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person's kept document in the derived shadow beside the shared one in the target,
    served to its person: its mark history, the row that words its notes, its links, and
    its anchors and open marks are read under the shadow, the history its open marks
    alone. Fails when a section reads the target's at the address, which are the shared
    document's. A caller whose labels do not admit the kept document is served the shared
    one: every section reads the target, its history every episode, as when the shadow
    holds nothing."""
    _shadow_sets(monkeypatch)
    reads = _Sections(stubs, monkeypatch)
    reads.one = [_row(SHADOW, 6, label=7)]
    reads.anchors = {SHADOW: [_anchor("kept")]}
    stubs.answers["stored_names"] = [_stored("ns", URI), _stored(SHADOW, URI, label=7)]
    (doc,) = (await ki.handle_knowledge_inspect(_inp(source_uri=URI))).listed
    assert reads.histories == [([KEPT], [KEPT])]
    assert reads.rows == [KEPT]
    assert reads.links_read() == [[KEPT]] and reads.into == [[KEPT]]
    assert reads.opened == [[KEPT]] and reads.owners == [[KEPT]]
    assert reads.anchors_read == [(SHADOW, [URI])]
    assert [m.mark_id for m in doc.stale_history or []] == [f"m-{SHADOW}"]
    assert [m.mark_id for m in doc.marks or []] == [f"m-{SHADOW}"]
    assert [a.anchor_key for a in doc.anchors or []] == ["kept"]

    # Without the kept set, the label condition serves the shared row alone.
    monkeypatch.setattr(label_scope, "_loader", None)
    reads = _Sections(stubs, monkeypatch)
    stubs.calls.clear()
    reads.one = [_row("ns", 4)]
    stubs.answers["stored_names"] = [_stored("ns", URI)]
    (doc,) = (await ki.handle_knowledge_inspect(_inp(source_uri=URI))).listed
    assert reads.histories == [([SHARED], [])]
    assert reads.rows == [SHARED]
    assert reads.links_read() == [[SHARED]] and reads.into == [[SHARED]]
    assert reads.opened == [[SHARED]] and reads.owners == [[SHARED]]
    assert reads.anchors_read == [("ns", [URI])]
    assert [m.mark_id for m in doc.stale_history or []] == ["m-ns"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored", "names", "keys"),
    [
        # A labelled write over the shared document moved it to the shadow.
        (SHADOW, [_stored("ns", URI, live=False), _stored(SHADOW, URI, label=8)], [SHARED, KEPT]),
        # A person's kept document never moved: the deleted shared one lends it nothing.
        (SHADOW, [_stored("ns", URI, live=False), _stored(SHADOW, URI, label=7)], [KEPT]),
        # An unlabelled write moved a labelled document back to the target: the shadow,
        # whose episodes may be of any label set, lends none.
        ("ns", [_stored("ns", URI), _stored(SHADOW, URI, live=False, label=8)], [SHARED]),
    ],
    ids=["moved", "kept", "moved back"],
)
async def test_a_documents_mark_history_follows_it_out_of_the_target(
    stubs: Stubs,
    monkeypatch: pytest.MonkeyPatch,
    stored: str,
    names: list[dict[str, Any]],
    keys: list[Key],
) -> None:
    """A document a labelled write moved from the target to its shadow keeps the episodes
    it left in the target, as it keeps its revisions there; a kept document takes none of a
    deleted shared one's, and the shadow lends none. A shadow's own episodes are never
    read. Fails when the history reads the stored name alone, the target's alone, or a
    shadow's episodes."""
    _shadow_sets(monkeypatch)
    reads = _Sections(stubs, monkeypatch)
    label = next(int(n["label_set_id"]) for n in names if n["namespace"] == stored)
    reads.one = [_row(stored, 6, label=label)]
    stubs.answers["stored_names"] = names
    (doc,) = (await ki.handle_knowledge_inspect(_inp(source_uri=URI))).listed
    assert reads.histories == [(keys, [KEPT] if KEPT in keys else [])]
    assert sorted(m.mark_id for m in doc.stale_history or []) == sorted(f"m-{ns}" for ns, _ in keys)


# The shadow address in turn: the caller's kept document (an episode closed when another
# person's write removed it), that person's kept document of a set the caller does not read
# (its episodes, closed when the caller's write removed it), and the caller's kept document
# again, with one open mark.
def _closed(mark_id: str) -> Any:
    """An episode a delete closed."""
    return _read(
        replace(_mark(mark_id=mark_id), open=False, closed_at=T1, closed_how="document_deleted")
    )


OWN_NOW = _mark(mark_id="m-own-now")


def _hidden(n: int) -> list[Any]:
    """`n` closed episodes of the hidden document."""
    return [_closed(f"m-hidden-{i}") for i in range(n)]


@pytest.mark.asyncio
@pytest.mark.parametrize("hidden", [0, 3, marks_read.HISTORY_MAX + 1])
async def test_a_kept_documents_history_serves_nothing_of_a_hidden_document_at_its_address(
    stubs: Stubs, monkeypatch: pytest.MonkeyPatch, hidden: int
) -> None:
    """Readable, hidden, readable at one shadow address: the caller's history serves its
    document's open mark alone, the same answer, `stale_history_more` and statements
    whatever the hidden document left there, its episodes or its ended edges. Fails when
    the shadow's episodes are read, which would be served and counted against
    `HISTORY_MAX`, or its ended edges, which would be served to `links_read.serve` and run
    its reads."""
    _shadow_sets(monkeypatch)
    reads = _Sections(stubs, monkeypatch)
    monkeypatch.setattr(ki.marks_read, "marks_for", MARKS_FOR)
    asked: list[Key] = []

    async def history_reads(org: str, ns: str, uri: str, *, limit: int) -> Any:
        asked.append((ns, uri))
        return [_read(OWN_NOW), *_hidden(hidden), _closed("m-own-earlier")][:limit]

    async def open_reads(org: str, keys: Any) -> Any:
        return {k: [_read(OWN_NOW)] for k in keys}

    edges = _real_marks_reads(monkeypatch, history_reads, open_reads, ended={KEPT: hidden})
    reads.one = [_row(SHADOW, 6, label=7)]
    stubs.answers["stored_names"] = [_stored(SHADOW, URI, label=7)]
    (doc,) = (await ki.handle_knowledge_inspect(_inp(source_uri=URI))).listed
    assert asked == []
    # The history's, the open marks' and the links section's: live edges alone, none found.
    assert edges.reads == [([KEPT], False)] * 3
    assert edges.served and all(served == {} for served in edges.served)
    assert [m.mark_id for m in doc.stale_history or []] == ["m-own-now"]
    assert doc.stale_history_more is False


@pytest.mark.asyncio
async def test_under_postgres_a_kept_documents_history_is_worded_from_its_own_head(
    stubs: Stubs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority the row that words a history's notes is the head of the
    name that stores the document, as `knowledge.get` reads it: a kept document's
    protection, held by its head in the shadow, words its open episode. Fails when the
    target's head is read. A head written there since under a set the caller does not hold
    words nothing, as no row does."""
    from server.core import pg
    from server.knowledge.store import pg_documents

    _shadow_sets(monkeypatch)
    reads = _Sections(stubs, monkeypatch)
    monkeypatch.setattr(documents_repo, "get_one", GET_ONE)
    heads: list[tuple[str, list[str]]] = []
    label = {"set": 7}

    async def get_many_by_uris(org: str, ns: str, uris: list[str], **_: Any) -> list[DocumentRow]:
        heads.append((ns, list(uris)))
        return [
            DocumentRow(
                org=org,
                namespace=ns,
                source_uri=u,
                doc_id="d",
                content="x",
                version=6,
                ingested_at=T1,
                protected_by="human:kim",
                label_set_id=label["set"],
            )
            for u in uris
        ]

    async def unpublished(org: str, ns: str) -> tuple[int, int]:
        return 0, 0

    async def rules_for_reader(org: str, namespaces: Any, **_: Any) -> dict[str, ReviewRules]:
        return dict.fromkeys(namespaces, NO_RULES)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_documents, "unpublished", unpublished)
    monkeypatch.setattr(documents_repo, "get_many_by_uris", get_many_by_uris)
    monkeypatch.setattr(document_rules, "review_actor", lambda: "process:ci-bot")
    monkeypatch.setattr(document_rules, "rules_for_reader", rules_for_reader)
    reads.one = [_row(SHADOW, 6, label=7)]
    stubs.answers["stored_names"] = [_stored("ns", URI), _stored(SHADOW, URI, label=7)]

    async def note() -> str:
        (doc,) = (await ki.handle_knowledge_inspect(_inp(source_uri=URI))).listed
        (episode,) = doc.stale_history or []
        return episode.note

    assert (await note()).endswith("protected: tell the user what should change")
    assert heads == [(SHADOW, [URI])]
    label["set"] = 9
    assert "protected" not in await note()


@pytest.mark.asyncio
async def test_a_kept_pair_listed_at_one_address_shows_each_documents_own_living_sections(
    stubs: Stubs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person's kept document and the shared one at one address, both listed: each
    carries the anchors, open marks and links stored under its own name, the kept one's
    notes worded under the target's review rules, which judge its writes. Fails when the
    pair's sections are read and matched by address, which gives both the shared
    document's, or when the kept document's notes take no rules."""
    _shadow_sets(monkeypatch)
    reads = _Sections(stubs, monkeypatch)
    stubs.answers["newest_documents"] = [_row(SHADOW, 6, label=7), _row("ns", 4)]
    stubs.answers["stored_names"] = [_stored("ns", URI), _stored(SHADOW, URI, label=7)]
    stubs.answers["document_chunks"] = []
    reads.anchors = {SHADOW: [_anchor("kept")], "ns": [_anchor("shared")]}

    async def rules_for_reader(org: str, namespaces: Any, **_: Any) -> dict[str, ReviewRules]:
        return dict.fromkeys(namespaces, ReviewRules(document_review="agent_drafts"))

    monkeypatch.setattr(document_rules, "review_actor", lambda: "process:ci-bot")
    monkeypatch.setattr(document_rules, "rules_for_reader", rules_for_reader)
    out = await ki.handle_knowledge_inspect(_inp())
    kept, shared = out.listed
    assert reads.opened == [[SHARED, KEPT]] and reads.owners == [[SHARED, KEPT]]
    assert sorted(reads.anchors_read) == [("ns", [URI]), (SHADOW, [URI])]
    assert reads.links_read() == [[SHARED, KEPT]] and reads.into == [[SHARED, KEPT]]
    assert [a.anchor_key for a in kept.anchors or []] == ["kept"]
    assert [a.anchor_key for a in shared.anchors or []] == ["shared"]
    assert [m.mark_id for m in kept.marks or []] == [f"m-{SHADOW}"]
    assert [m.mark_id for m in shared.marks or []] == ["m-ns"]
    for doc in (kept, shared):
        assert doc.marks and "held as a draft" in doc.marks[0].note


@pytest.mark.asyncio
async def test_a_listing_of_shadow_documents_alone_words_their_notes_by_the_targets_rules(
    stubs: Stubs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every listed document is stored in the shadow: the rules its notes are worded from
    are the target's, found under the target's name and under the shadow's, whichever the
    note looks up. Fails when they are held under the shadow's name alone, where a lookup
    by target finds none and the notes say publish where the target holds a draft."""
    _shadow_sets(monkeypatch)
    _Sections(stubs, monkeypatch)
    stubs.answers["newest_documents"] = [_row(SHADOW, 6, label=7)]
    stubs.answers["stored_names"] = [_stored(SHADOW, URI, label=7)]
    stubs.answers["document_chunks"] = []
    drafts = ReviewRules(document_review="agent_drafts")
    given: list[Mapping[str, ReviewRules]] = []
    fields = list_living.Living.fields

    def spied(self: Any, row: Any, rules: Mapping[str, ReviewRules]) -> Any:
        given.append(rules)
        return fields(self, row, rules)

    async def rules_for_reader(org: str, namespaces: Any, **_: Any) -> dict[str, ReviewRules]:
        return dict.fromkeys(namespaces, drafts)

    monkeypatch.setattr(list_living.Living, "fields", spied)
    monkeypatch.setattr(document_rules, "review_actor", lambda: "process:ci-bot")
    monkeypatch.setattr(document_rules, "rules_for_reader", rules_for_reader)
    (kept,) = (await ki.handle_knowledge_inspect(_inp())).listed
    assert [{k: given[0].get(k) for k in ("ns", SHADOW)}] == [{"ns": drafts, SHADOW: drafts}]
    assert kept.marks and "held as a draft" in kept.marks[0].note


@pytest.mark.asyncio
async def test_a_listed_kept_code_documents_notes_redraft_it_under_the_target(
    stubs: Stubs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A listed code document drafted from code and stored in the shadow: its marks' notes,
    worded from its owner row under the shadow, name the target in the redraft command, as
    the history's do. Fails when the command takes the row's namespace, the shadow, which
    no write names."""
    _shadow_sets(monkeypatch)
    reads = _Sections(stubs, monkeypatch)
    sha = "c" * 64
    meta = {"digest": "d" * 64, "commit": "4be1c2d0a9f3", "drafted_sha256": sha}
    reads.owner = {
        "tags": ["source-kind:code_doc", "repo:r1"],
        "code_doc_meta": json.dumps(meta | {"paths": ["src/pkg/storage"]}),
        "content_sha256": sha,
    }
    stubs.answers["newest_documents"] = [_row(SHADOW, 6, label=7)]
    stubs.answers["stored_names"] = [_stored(SHADOW, URI, label=7)]
    stubs.answers["document_chunks"] = []
    (kept,) = (await ki.handle_knowledge_inspect(_inp())).listed
    (mark,) = kept.marks or []
    assert "`loom docs from-code src/pkg/storage --repo widgets --namespace ns`" in mark.note
    assert naming.SHADOW_SUFFIX not in mark.note


@pytest.mark.asyncio
async def test_marks_for_reads_no_episode_of_a_document_whose_history_is_its_open_marks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`marks_for` with a history reads every listed document's episodes and ended edges
    but those of `open_only`, which serve their open marks alone and read their live
    edges. Fails when such a document's episodes or ended edges are read, or when the
    episodes read go to another document than their own."""
    held = _mark(mark_id="m-open")
    asked: list[Key] = []

    async def history_reads(org: str, ns: str, uri: str, *, limit: int) -> Any:
        asked.append((ns, uri))
        return [_read(_mark(mark_id=f"m-old-{ns}")), _read(held)]

    async def open_reads(org: str, keys: Any) -> Any:
        return {k: [_read(held)] for k in keys}

    edges = _real_marks_reads(monkeypatch, history_reads, open_reads, ended={SHARED: 1, KEPT: 1})
    page = await marks_read.marks_for(
        "o", [SHARED, KEPT], tracking=False, history=True, open_only=[KEPT]
    )
    served = marks_read.served(page)
    assert asked == [SHARED]
    assert sorted(edges.reads) == [([SHARED], True), ([KEPT], False)]
    assert edges.served == [{SHARED: ["e-ns-0"]}]
    assert sorted(m.mark_id for m in served[KEPT].marks) == ["m-open"]
    assert sorted(m.mark_id for m in served[SHARED].marks) == ["m-old-ns", "m-open"]


def test_a_kept_code_documents_redraft_names_the_namespace_a_write_names() -> None:
    """A code document drafted from code and stored in the derived shadow is redrafted by
    naming its target, as every write names it: its redraft command, in a history's notes
    and in a listed document's, is that of the same document in the target. Fails when the
    command names the shadow, which no write takes."""
    sha = "c" * 64
    meta = {"digest": "d" * 64, "commit": "4be1c2d0a9f3", "drafted_sha256": sha}

    def listed(namespace: str) -> str:
        row = {
            "namespace": namespace,
            "source_uri": "code-doc:github.com/acme/shop/src/pkg/storage",
            "tags": ["source-kind:code_doc", "repo:r1"],
            "code_doc_meta": json.dumps(meta | {"paths": ["src/pkg/storage"]}),
            "content_sha256": sha,
        }
        return list_living._owner(cast(Any, row), {"r1": "shop"}).redraft

    def redraft(namespace: str) -> str:
        row = DocumentRow(
            org="o",
            namespace=namespace,
            source_uri="code-doc:github.com/acme/shop/src/pkg/storage",
            doc_id="d",
            content="x",
            version=1,
            ingested_at=T1,
            tags=["source-kind:code_doc", "repo:r1"],
            metadata=json.dumps({"loom_code_doc": meta | {"paths": ["src/pkg/storage"]}}),
            content_sha256=sha,
        )
        owner = document_rules.text_owner_of(row, uri=row.source_uri, repo_names={"r1": "shop"})
        return owner.redraft

    elsewhere = "loom docs from-code src/pkg/storage --repo shop --namespace team-arch"
    trunk = "loom docs from-code src/pkg/storage --repo shop"
    for words in (redraft, listed):
        assert words(naming.shadow_of("team-arch")) == words("team-arch") == elsewhere
        assert words(naming.shadow_of("shop")) == words("shop") == trunk


class _Edges:
    """The edges store under the real `links_read.page_links`: each read's documents and
    whether it took ended edges, and the declared edges `serve` was given, by document.
    `ended` counts each address's ended edges, which only a read with ended ones finds."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, ended: Mapping[Key, int]) -> None:
        self.reads: list[tuple[list[Key], bool]] = []
        self.served: list[dict[Key, list[str]]] = []

        async def of_documents(
            org: str, docs: Any, *, include_ended: bool = False, **_: Any
        ) -> Any:
            self.reads.append((sorted(docs), include_ended))
            if not include_ended:
                return []
            return [_ended_edge(k, i) for k in docs for i in range(ended.get(k, 0))]

        async def naming_edges(*_: Any, **__: Any) -> list[Any]:
            return []

        async def serve(org: str, links: Any) -> Any:
            self.served.append(
                {k: [str(e["edge_id"]) for e in edges] for k, edges in links.declared.items()}
            )
            return ki.links_read.NO_LINKS

        monkeypatch.setattr(ki.links_read, "page_links", PAGE_LINKS)
        monkeypatch.setattr(ki.links_read.document_links, "of_documents", of_documents)
        monkeypatch.setattr(ki.links_read.document_links, "naming", naming_edges)
        monkeypatch.setattr(ki.links_read, "serve", serve)


def _ended_edge(key: Key, i: int) -> dict[str, Any]:
    """An ended derived_from edge the document at `key` declared."""
    return {
        "namespace": key[0],
        "source_uri": key[1],
        "kind": "derived_from",
        "edge_id": f"e-{key[0]}-{i}",
        "tombstoned_at": T1,
    }


def _real_marks_reads(
    monkeypatch: pytest.MonkeyPatch,
    history_reads: Any,
    open_reads: Any,
    *,
    ended: Mapping[Key, int] | None = None,
) -> _Edges:
    """The real `marks_for` over the mark store reads given, and the edges store `_Edges`
    holds; no other row."""

    async def nothing(*_: Any, **__: Any) -> Any:
        return {}

    monkeypatch.setattr(marks_read, "configured_repositories", lambda _org: {})
    monkeypatch.setattr(document_marks, "history_reads", history_reads)
    monkeypatch.setattr(document_marks, "open_reads", open_reads)
    monkeypatch.setattr(marks_read.document_parses, "section_index", nothing)
    monkeypatch.setattr(marks_read.document_anchors, "tracking_of", nothing)
    monkeypatch.setattr(marks_read.CodeReaders, "reads_many", _reads_widgets)
    monkeypatch.setattr(marks_read.check_state, "check_states", _checked)
    return _Edges(monkeypatch, ended or {})


async def _reads_widgets(*_: Any, **__: Any) -> dict[str, bool]:
    return {"widgets": True}


async def _checked(*_: Any, **__: Any) -> Any:
    return {"r1": _check()}
