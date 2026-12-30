"""knowledge.inspect's sections of a document stored in the derived shadow.

A labelled document is stored in its target's derived shadow, and so are its marks, its
parse record, its anchors and the links it declares. Each per-document section of the
report (the mark history and the row that words its notes, the links, the anchors and
the open marks) is read under the name that stores the row the report serves, so a
person's kept document and the shared one at its address each show their own, and a
caller whose labels do not admit the shadow's row is served the shared one and reads
every section as when the shadow holds nothing. The mark history follows a document a
write moved between the two names, as its revisions do. A mark row holds no label
column, so a history read under the shadow takes only the episodes that ended at or
after the oldest ingestion of the document there the caller reads, and those open now:
an earlier one was of a document the shadow held at the address before, or of a version
of a label the caller does not hold.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import datetime
from typing import Any

import pytest

from server.core import label_scope, naming
from server.core.label_scope import LabelScope
from server.core.past_time import bound_time
from server.knowledge.api.models_anchors import AnchorOut
from server.knowledge.app import anchor_views, document_rules, marks_read
from server.knowledge.app import inspect as ki
from server.knowledge.app.inspect_living import document_living
from server.knowledge.app.marks_read import DocumentMarks, PageMarks
from server.knowledge.domain.document_review import NO_RULES, ReviewRules
from server.knowledge.store import document_marks
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import inspect as store
from server.knowledge.store import past_time as past_store
from server.knowledge.store.documents import DocumentRow
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.test_knowledge_inspect import (
    NEWEST,
    T1,
    V_FIRST,
    Stubs,
    _inp,
    _shadow_sets,
    _stored,
)
from tests.unit.test_marks_read import _check, _mark, _read

SHADOW, URI = naming.shadow_of("ns"), "docs/k.md"
KEPT, SHARED = (SHADOW, URI), ("ns", URI)
Key = tuple[str, str]
# The keyed row read a history's notes are worded from, before a case replaces it.
GET_ONE = documents_repo.get_one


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
    with the bounds it was given, and the open ones'), the oldest ingestions a history's
    bounds come from, the row that words the history's notes, the pages built from the
    document, and the owner rows and anchors the open marks read. Each document holds one
    open mark, named after the name that stores it, and the anchors `anchors` names by
    namespace."""

    def __init__(self, stubs: Stubs, monkeypatch: pytest.MonkeyPatch) -> None:
        self.stubs = stubs
        self.one: list[dict[str, Any]] = []
        self.first: dict[str, int] = {}
        self.anchors: dict[str, list[AnchorOut]] = {}
        self.histories: list[tuple[list[Key], Mapping[Key, datetime | None] | None]] = []
        self.opened: list[list[Key]] = []
        self.first_read: list[str] = []
        self.rows: list[Key] = []
        self.into: list[list[Key]] = []
        self.owners: list[list[Key]] = []
        self.anchors_read: list[tuple[str, list[str]]] = []

        async def one_document(org: str, ns: str, uri: str) -> list[dict[str, Any]]:
            return self.one

        async def marks_for(
            org: str,
            keys: list[Key],
            *,
            tracking: bool = True,
            history: bool = False,
            replaced_by: bool = False,
            history_since: Mapping[Key, datetime | None] | None = None,
        ) -> PageMarks:
            if history:
                self.histories.append((sorted(keys), history_since))
            else:
                self.opened.append(sorted(keys))
            docs = {
                k: DocumentMarks(k, None, (_read(_mark(mark_id=f"m-{k[0]}")),), ()) for k in keys
            }
            return PageMarks(org, docs, {"widgets": True}, {"r1": _check()}, {"r1": "widgets"})

        async def first_ingestions(org: str, ns: str, uri: str) -> dict[str, int]:
            self.first_read.append(uri)
            return self.first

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
            return [{**row, "namespace": ns, "source_uri": uri} for ns, uri in keys]

        async def documents_served(org: str, ns: str, uris: Any) -> dict[str, list[AnchorOut]]:
            self.anchors_read.append((ns, sorted(uris)))
            return {u: self.anchors.get(ns, []) for u in uris}

        monkeypatch.setattr(store, "one_document", one_document)
        monkeypatch.setattr(ki.marks_read, "marks_for", marks_for)
        monkeypatch.setattr(past_store, "first_ingestions", first_ingestions)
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
    its anchors and open marks are read under the shadow, and its history is bounded by its
    oldest ingestion there the caller reads. Fails when a section reads the target's at
    the address, which are the shared document's. A caller whose labels do not admit the
    kept document is served the shared one: every section reads the target, as when the
    shadow holds nothing, and no read of the shadow's ingestions runs."""
    _shadow_sets(monkeypatch)
    reads = _Sections(stubs, monkeypatch)
    reads.one = [_row(SHADOW, 6, label=7)]
    # The target's oldest ingestion bounds none of its episodes.
    reads.first = {"ns": V_FIRST - 1, SHADOW: V_FIRST}
    reads.anchors = {SHADOW: [_anchor("kept")]}
    stubs.answers["stored_names"] = [_stored("ns", URI), _stored(SHADOW, URI, label=7)]
    (doc,) = (await ki.handle_knowledge_inspect(_inp(source_uri=URI))).listed
    assert reads.histories == [([KEPT], {KEPT: bound_time(V_FIRST)})]
    assert reads.first_read == [URI]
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
    assert reads.histories == [([SHARED], {})]
    assert reads.first_read == []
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
        # An unlabelled write moved a labelled document back to the target.
        ("ns", [_stored("ns", URI), _stored(SHADOW, URI, live=False, label=8)], [SHARED, KEPT]),
    ],
    ids=["moved", "kept", "moved back"],
)
async def test_a_documents_mark_history_follows_it_across_a_move(
    stubs: Stubs,
    monkeypatch: pytest.MonkeyPatch,
    stored: str,
    names: list[dict[str, Any]],
    keys: list[Key],
) -> None:
    """A document a write moved between the target and its shadow keeps the episodes it
    left under the other name, as it keeps its revisions there; a kept document takes none
    of a deleted shared one's. Only the shadow's episodes are bounded. Fails when the
    history reads the stored name alone, or the target's alone."""
    _shadow_sets(monkeypatch)
    reads = _Sections(stubs, monkeypatch)
    label = next(int(n["label_set_id"]) for n in names if n["namespace"] == stored)
    reads.one = [_row(stored, 6, label=label)]
    # The target's oldest ingestion bounds none of its episodes.
    reads.first = {"ns": V_FIRST - 1, SHADOW: V_FIRST}
    stubs.answers["stored_names"] = names
    (doc,) = (await ki.handle_knowledge_inspect(_inp(source_uri=URI))).listed
    assert reads.histories == [(keys, {KEPT: bound_time(V_FIRST)})]
    assert sorted(m.mark_id for m in doc.stale_history or []) == sorted(f"m-{ns}" for ns, _ in keys)


@pytest.mark.asyncio
async def test_a_history_under_the_shadow_with_no_ingestion_the_caller_reads_takes_open_marks(
    stubs: Stubs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No ingestion stored under the shadow at the address holds a chunk the caller
    reads: the history bounds the shadow's episodes to those open now. Fails when such a
    name's episodes are read unbounded."""
    _shadow_sets(monkeypatch)
    reads = _Sections(stubs, monkeypatch)
    reads.one = [_row(SHADOW, 6, label=7)]
    reads.first = {"ns": V_FIRST}
    stubs.answers["stored_names"] = [_stored(SHADOW, URI, label=7)]
    await ki.handle_knowledge_inspect(_inp(source_uri=URI))
    assert reads.histories == [([KEPT], {KEPT: None})]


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
    reads.first = {SHADOW: V_FIRST}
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
@pytest.mark.parametrize("bound", [None, datetime(2026, 1, 2)], ids=["open only", "bounded"])
async def test_a_bounded_history_reads_the_episodes_its_bound_keeps(
    monkeypatch: pytest.MonkeyPatch, bound: datetime | None
) -> None:
    """`marks_for` reads a bounded key's episodes with its bound, and for a key bound to
    none reads no episode, serving its open marks alone; a key with no bound reads every
    episode. Fails when a bound is dropped on the way to the statement."""
    held = _mark(mark_id="m-open")
    asked: list[tuple[Key, datetime | None]] = []

    async def history_reads(
        org: str, ns: str, uri: str, *, limit: int, ended_since: datetime | None = None
    ) -> Any:
        asked.append(((ns, uri), ended_since))
        return [_read(_mark(mark_id=f"m-old-{ns}")), _read(held)]

    async def open_reads(org: str, keys: Any) -> Any:
        return {k: [_read(held)] for k in keys}

    async def nothing(*_: Any, **__: Any) -> Any:
        return {}

    monkeypatch.setattr(marks_read, "configured_repositories", lambda _org: {})
    monkeypatch.setattr(document_marks, "history_reads", history_reads)
    monkeypatch.setattr(document_marks, "open_reads", open_reads)
    monkeypatch.setattr(marks_read.document_parses, "section_index", nothing)
    monkeypatch.setattr(marks_read.links_read, "page_links", _page_links)
    monkeypatch.setattr(marks_read.links_read, "serve", _serve)
    monkeypatch.setattr(marks_read.document_anchors, "tracking_of", nothing)
    monkeypatch.setattr(marks_read.CodeReaders, "reads_many", _reads_widgets)
    monkeypatch.setattr(marks_read.check_state, "check_states", _checked)
    page = await marks_read.marks_for(
        "o", [SHARED, KEPT], tracking=False, history=True, history_since={KEPT: bound}
    )
    served = marks_read.served(page)
    expected = [(SHARED, None)] + ([] if bound is None else [(KEPT, bound)])
    assert sorted(asked) == sorted(expected)
    kept = sorted(m.mark_id for m in served[KEPT].marks)
    assert kept == (["m-open"] if bound is None else [f"m-old-{SHADOW}", "m-open"])


async def _page_links(*_: Any, **__: Any) -> Any:
    return ki.links_read.PageLinks({})


async def _serve(*_: Any, **__: Any) -> Any:
    return ki.links_read.NO_LINKS


async def _reads_widgets(*_: Any, **__: Any) -> dict[str, bool]:
    return {"widgets": True}


async def _checked(*_: Any, **__: Any) -> Any:
    return {"r1": _check()}


# The statements, run on clickhouse-local against the real tables.
needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
READ_SET, HIDDEN_SET = 7, 8


def _chunk(namespace: str, version: int, *, label: int = 0) -> str:
    return (
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, doc_version, "
        "embedding_model, embedding_dim, embedding, label_set_id) VALUES "
        f"('o', '{namespace}', '{URI}', 0, 'text', {version}, 'embed-a', 3072, "
        f"arrayWithConstant(3072, toBFloat16(0.1)), {label})"
    )


# The shadow held a person's kept document of a set the caller does not read at the
# address (versions 1 and 2, deleted since), and holds the caller's own kept one now
# (versions 5 and 6); the shared document in the target is at versions 3 and 4.
EARLIER = [_chunk(SHADOW, 1, label=HIDDEN_SET), _chunk(SHADOW, 2, label=HIDDEN_SET)]
NOW = [
    _chunk("ns", 3),
    _chunk("ns", 4),
    _chunk(SHADOW, 5, label=READ_SET),
    _chunk(SHADOW, 6, label=READ_SET),
]


def _reads_sets(monkeypatch: pytest.MonkeyPatch, sets: tuple[int, ...]) -> None:
    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={SHADOW: sets} if sets else {})

    monkeypatch.setattr(label_scope, "_loader", load)


@needs_clickhouse
@pytest.mark.parametrize(
    ("sets", "first"),
    [
        ((READ_SET,), {"ns": 3, SHADOW: 5}),
        ((READ_SET, HIDDEN_SET), {"ns": 3, SHADOW: 1}),
        ((), {"ns": 3}),
    ],
    ids=["own", "both", "none"],
)
def test_the_oldest_ingestion_under_the_shadow_is_of_the_chunks_the_caller_reads(
    monkeypatch: pytest.MonkeyPatch, sets: tuple[int, ...], first: dict[str, int]
) -> None:
    """The oldest ingestion stored under each name at the address that holds a chunk the
    caller's label condition admits: fails when the read takes every chunk under the
    shadow, which would bound a kept document's history by a hidden earlier document's
    ingestions. A hidden document's chunks change no answer."""
    _reads_sets(monkeypatch, sets)
    ch = LocalCH(ddl("chunks"), *EARLIER, *NOW)
    got = asyncio.run(past_store.first_ingestions("o", "ns", URI, ch=ch))
    assert got == first
    if sets == (READ_SET,):
        alone = LocalCH(ddl("chunks"), *NOW)
        assert asyncio.run(past_store.first_ingestions("o", "ns", URI, ch=alone)) == got


def _episode(mark_id: str, opened: str, *, closed: str | None, changed: str | None = None) -> str:
    """An episode of the shadow's document at the address; `closed` None leaves it open."""
    closed_at = "NULL" if closed is None else f"'{closed}'"
    return (
        "INSERT INTO loom.document_marks (org, namespace, source_uri, section_key, cause, "
        "mark_id, open, worst_state, opened_at, changed_at, closed_at, version) VALUES "
        f"('o', '{SHADOW}', '{URI}', 's', 'code', '{mark_id}', {int(closed is None)}, 'changed', "
        f"'{opened}', '{changed or opened}', {closed_at}, 1)"
    )


def _open(mark_id: str, opened: str) -> str:
    return (
        "INSERT INTO loom.document_open_marks (org, namespace, source_uri, section_key, cause, "
        "mark_id, worst_state, opened_at, changed_at, version) VALUES "
        f"('o', '{SHADOW}', '{URI}', 's', 'code', '{mark_id}', 'changed', '{opened}', "
        f"'{opened}', 1)"
    )


# The caller's oldest ingestion under the shadow was written on 2026-01-10.
BOUND = datetime(2026, 1, 10)
EARLIER_ID = "00000000-0000-0000-0000-000000000001"  # closed when that document was deleted
ORPHAN_ID = "00000000-0000-0000-0000-000000000002"  # an earlier write cut it off, open
OWN_ID = "00000000-0000-0000-0000-000000000003"  # the caller's document's, closed since
HELD_ID = "00000000-0000-0000-0000-000000000004"  # opened before the bound, open now
EPISODES = [
    ddl("document_marks"),
    ddl("document_open_marks"),
    _episode(EARLIER_ID, "2026-01-02 00:00:00", closed="2026-01-05 00:00:00"),
    _episode(ORPHAN_ID, "2026-01-03 00:00:00", closed=None, changed="2026-01-04 00:00:00"),
    _episode(OWN_ID, "2026-01-11 00:00:00", closed="2026-01-12 00:00:00"),
    _episode(HELD_ID, "2026-01-01 00:00:00", closed=None),
    _open(HELD_ID, "2026-01-01 00:00:00"),
]


@needs_clickhouse
def test_a_bounded_history_read_leaves_out_the_episodes_that_ended_before_its_bound() -> None:
    """An episode that closed before the bound, or that a cut write left open and that
    last changed before it, is left out; one that ended after it, or that is open now
    whenever it opened, is read, and the read's bound counts only those. Fails when the
    bound is applied after the limit, or leaves out a mark open now."""
    ch = LocalCH(*EPISODES)

    def ids(**kw: Any) -> list[str]:
        rows = asyncio.run(document_marks.history_reads("o", SHADOW, URI, ch=ch, **kw))
        return [r.mark.mark_id for r in rows]

    assert ids(limit=10) == [OWN_ID, ORPHAN_ID, EARLIER_ID, HELD_ID]
    assert ids(limit=10, ended_since=BOUND) == [OWN_ID, HELD_ID]
    assert ids(limit=2, ended_since=BOUND) == [OWN_ID, HELD_ID]
