"""The write side of `derived_from`: a write plans its own edges and source mark in its
wave, and the pages built from a source that changed are observed in claim waves of
their own, the ones past the inline limit or kept by another holder left to the
reconcile.

A defect these fail on: a write without `derived_from` that reads the links tables; a
rebuild that leaves its part open or answers no cleared mark; two effects on one page
written as two versions (the second loses the first); an effect on a page that is not
live, or that a live document replaces; more than the inline limit written in the route;
an effect on a page the route holds taken again (ClaimNested), also across its effect
waves; a wave that inserts a table twice or outside its claims; a moved page whose edges
keep the old identity, are read from a replica behind, or sit beside the edges its new
address held; a moved document that leaves its rests_on edges behind; a new document over
a deleted page that takes the page's edges, its rests_on edges included; a new revision
whose pages are not observed (a reindex over a title edit); a part named by an address
its reader cannot read, or a failed naming read that fails a stored write; a link plan
that reads the open marks its wave read; a new replaces link that leaves a mark of its
target open, or closes one without naming the link; a deleted document whose replaces
links stay live; a frontmatter link an older build's edit dropped that no later write
ends; a bulk write that claims again a replaced document it holds (in the replacer's wave
or an earlier one), or leaves its marks open; a write of a document a live document
replaces (a restore, an older source revision) that opens a source mark on it; a rests_on
edge built while the decision links gate is closed; a write whose counted work or memos
take anything from the pages built from it or from the close of the marks of a document
it newly replaces, both of which read documents its caller may not read."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import context, fail_closed, namespace_labels
from server.core import ch, governance_journal, label_scope, leases, naming, pg, request_work
from server.core.ch import sequential_reads_active
from server.core.diagnostics import codes_only
from server.knowledge.api.models_anchors import MarkRef
from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
from server.knowledge.app import (
    anchor_reconcile,
    anchoring,
    document_effects,
    legal_holds,
    link_effects,
    link_targets,
    mark_writes,
    source_claims,
    writes,
)
from server.knowledge.app.anchoring import AnchorOutcome, RevisionPlan
from server.knowledge.app.document_effects import WriteContext
from server.knowledge.app.link_effects import LinkItem, LinkWave, ObserveEdges
from server.knowledge.app.link_targets import LinkPlan, ResolvedSource
from server.knowledge.app.mark_writes import WavePlan
from server.knowledge.domain import document_links as rules
from server.knowledge.domain import marks
from server.knowledge.domain.document_links import TargetHead
from server.knowledge.domain.marks import Mark
from server.knowledge.domain.sections import DOCUMENT_KEY
from server.knowledge.store import document_anchors, document_links, document_marks, document_parses
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.document_links import LinkRow
from server.knowledge.store.document_marks import (
    DocIdentity,
    DocRow,
    EpisodeLabel,
    OpenMarkRow,
    open_row,
)
from server.knowledge.store.documents import DocumentRow
from server.memory.app import decision_targets
from server.memory.app.decision_targets import KeyState, Resolution
from server.observability import degradations, event_args
from server.transport.http import server_timing_header
from tests.unit.principals import acting_as, principal
from tests.unit.source_claims_fake import FakeLeases

ORG, NS = "acme", "docs"
PAGE = (NS, "kb/summary.md")
A, B, C = "kb/a.md", "kb/b.md", "kb/c.md"
AT = datetime(2026, 12, 1, 9, 0)


def _doc(uri: str = PAGE[1], *, revision: int = 2, sha: str = "p2", **over: Any) -> DocumentRow:
    fields: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "source_uri": uri,
        "doc_id": f"d-{uri}",
        "content": "# Page\n",
        "version": 10,
        "revision": revision,
        "content_sha256": sha,
        "ingested_at": AT,
        "user_id": "ada",
    }
    return DocumentRow(**(fields | over))


def _edge(edge_id: str, uri: str, page: tuple[str, str] = PAGE, **over: Any) -> LinkRow:
    fields: dict[str, Any] = {
        "org": ORG,
        "namespace": page[0],
        "source_uri": page[1],
        "kind": "derived_from",
        "edge_id": edge_id,
        "user_id": "ada",
        "target_namespace": NS,
        "target_uri": uri,
        "target_key": rules.target_key(ORG, NS, uri),
        "target_revision": 3,
        "target_sha256": "h3",
        "target_user_id": "-",
        "target_revision_now": 3,
    }
    return document_links.link_row(**(fields | over))


@dataclass(frozen=True)
class _Insert:
    table: str
    rows: int
    held: frozenset[str]  # the source claims held at it


class _Store:
    """The links and marks tables in memory, read by document, with the sources' heads;
    every insert is recorded with the claims held at it, and lands: an edge version
    replaces the edge's unless that one's is higher (`ReplacingMergeTree(version)`), an
    open-mark version the document's source mark, an episode version its episode's label
    columns, which a shadow document's wave reads. Source claims
    are taken in memory (`leases`) and documents the reconcile is asked to look at are
    kept (`focused`)."""

    def __init__(self) -> None:
        self.edges: list[LinkRow] = []
        self.marks: dict[tuple[str, str], list[Mark]] = {}
        # (org, namespace, source_uri, cause, mark_id) -> (version, label) of its newest
        self.episodes: dict[tuple[str, ...], tuple[int, EpisodeLabel]] = {}
        self.reads: list[str] = []
        self.sequential: list[bool] = []  # whether each edges read was sequential
        self.dead: set[tuple[str, str]] = set()
        self.heads: dict[tuple[str, str], TargetHead] = {}
        self.inserts: list[_Insert] = []
        self.focused: list[tuple[str, str]] = []
        self.leases = FakeLeases()

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def of_documents(
            org: str,
            docs: Any,
            *,
            kinds: Any = ("derived_from",),
            include_ended: bool = False,
            **_: Any,
        ) -> list[LinkRow]:
            self.reads.append("edges")
            self.sequential.append(sequential_reads_active())
            wanted = set(docs)
            return [
                e
                for e in self.edges
                if (e["namespace"], e["source_uri"]) in wanted
                and e["kind"] in kinds
                and (include_ended or e["tombstoned_at"] is None)
            ]

        async def naming(org: str, targets: Any, *, kind: str, limit: int, **_: Any) -> Any:
            self.reads.append(f"naming {kind}")
            wanted = set(targets)
            live = [e for e in self.edges if e["tombstoned_at"] is None and e["kind"] == kind]
            return [e for e in live if (e["target_namespace"], e["target_uri"]) in wanted][:limit]

        async def open_of_documents(org: str, docs: Any) -> dict[Any, list[Mark]]:
            self.reads.append("marks")
            return {d: self.marks[d] for d in docs if d in self.marks}

        async def open_rows_of_documents(org: str, docs: Any, **_: Any) -> list[OpenMarkRow]:
            self.reads.append("marks")
            whose = DocRow(ORG, DocIdentity("-", "ada", "-"), "human:ada", {}, 1)
            return [open_row(m, whose) for d in docs for m in self.marks.get(d, [])]

        async def records(org: str, ns: str, uris: Any, **_: Any) -> dict[str, Any]:
            return {}  # no parse record: each document's plan reads what it needs

        async def text_stamps(org: str, keys: Any, **_: Any) -> dict[Any, Any]:
            return {}  # no parse record, as `records` reads none

        async def episode_labels(keys: Any, **_: Any) -> dict[Any, EpisodeLabel]:
            self.reads.append("labels")
            return {k: self.episodes[k][1] for k in keys if k in self.episodes}

        async def open_key_versions(org: str, keys: Any, **_: Any) -> dict[Any, int]:
            held = {
                (m.namespace, m.source_uri, m.section_key, m.cause): m.version
                for ms in self.marks.values()
                for m in ms
            }
            return {k: held[k] for k in keys if k in held}

        async def document_heads(org: str, docs: Any) -> dict[tuple[str, str], Any]:
            return dict.fromkeys(set(docs) - self.dead)

        async def heads(org: str, targets: Any) -> dict[tuple[str, str], TargetHead]:
            return {t: self.heads[t] for t in targets if t in self.heads}

        async def focus(org: str, *, documents: Any, **_: Any) -> None:
            self.focused += list(documents)

        async def links_in(rows: Any, **_: Any) -> None:
            self._landed(document_links.TABLE, rows)
            for r in rows:
                held = [e for e in self.edges if e["edge_id"] == r["edge_id"]]
                if held and held[0]["version"] > r["version"]:
                    continue
                self.edges = [e for e in self.edges if e["edge_id"] != r["edge_id"]] + [r]

        async def marks_in(table: str, rows: Any, **_: Any) -> None:
            self._landed(table, rows)
            for r in rows if table == document_marks.EPISODES else ():
                key = (r["org"], r["namespace"], r["source_uri"], r["cause"], str(r["mark_id"]))
                label = EpisodeLabel(
                    (int(r["label_set_id"]), tuple(r["reach_removed"])), bool(r["withheld"])
                )
                if key not in self.episodes or self.episodes[key][0] <= r["version"]:
                    self.episodes[key] = (int(r["version"]), label)
            if table == document_marks.OPEN:
                for r in rows:
                    m = document_marks.mark_of(r)
                    self.marks[(m.namespace, m.source_uri)] = [m] if m.open else []

        def rows_in(table: str) -> Callable[..., Awaitable[None]]:
            async def insert(rows: Any, **_: Any) -> None:
                self._landed(table, rows)

            return insert

        monkeypatch.setattr(leases, "holding_all", self.leases.holding_all)
        monkeypatch.setattr(document_links, "of_documents", of_documents)
        monkeypatch.setattr(document_links, "naming", naming)
        monkeypatch.setattr(document_marks, "open_of_documents", open_of_documents)
        monkeypatch.setattr(document_marks, "open_rows_of_documents", open_rows_of_documents)
        monkeypatch.setattr(document_marks, "open_key_versions", open_key_versions)
        monkeypatch.setattr(document_parses, "records", records)
        monkeypatch.setattr(document_parses, "text_stamps", text_stamps)
        monkeypatch.setattr(document_marks, "episode_labels", episode_labels)
        monkeypatch.setattr(link_targets, "document_heads", document_heads)
        monkeypatch.setattr(link_targets, "heads", heads)
        monkeypatch.setattr(anchor_reconcile, "focus", focus)
        monkeypatch.setattr(document_links, "insert", links_in)
        monkeypatch.setattr(document_marks, "insert", marks_in)
        monkeypatch.setattr(document_anchors, "insert", rows_in("loom.document_anchors"))
        monkeypatch.setattr(document_parses, "insert", rows_in("loom.document_parses"))

    def _landed(self, table: str, rows: Any) -> None:
        if rows:  # a store inserts nothing for no rows
            self.inserts.append(_Insert(table, len(rows), frozenset(self.leases.held)))

    def edge(self, edge_id: str) -> LinkRow:
        (row,) = [e for e in self.edges if e["edge_id"] == edge_id]
        return row

    def source_parts(self, doc: tuple[str, str]) -> list[tuple[str, str]]:
        """(edge id, state) of the open parts of the document's source mark."""
        return [
            (p["key"], p["state"])
            for m in self.marks.get(doc, [])
            if m.cause == "source" and m.open
            for p in marks.open_parts(m)
        ]

    def waves(self) -> list[list[_Insert]]:
        """The inserts grouped by the claims held at them: one group per claim wave."""
        out: dict[frozenset[str], list[_Insert]] = {}
        for i in self.inserts:
            out.setdefault(i.held, []).append(i)
        return list(out.values())


def _foreign(store: _Store) -> link_effects.Foreign:
    """The wave's lookup of the open marks a head does not serve (`WaveReads.foreign`),
    over the marks `store` holds."""
    marks_held = {(ORG, *k): list(ms) for k, ms in store.marks.items()}
    return anchoring.WaveReads({}, marks_held).foreign


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    s = _Store()
    s.install(monkeypatch)
    return s


def _item(links: LinkPlan | None, *, prior: DocumentRow | None = None) -> LinkItem:
    return LinkItem(
        key=PAGE,
        prior=prior or _doc(),
        row=_doc(revision=3, sha="p3"),
        links=links,
        actor="human:ada",
        channel="cli",
    )


def _source(uri: str, revision: int, head: TargetHead, index: int = 0) -> ResolvedSource:
    return ResolvedSource(index, NS, uri, rules.target_key(ORG, NS, uri), revision, head)


def _source_mark(*edges: LinkRow, now: int = 4, page: tuple[str, str] = PAGE) -> Mark:
    changes = []
    for e in edges:
        o = rules.observe(document_links.facts(e), TargetHead(now, f"h{now}", "-", False))
        assert o.part is not None
        changes.append(o.part)
    out = marks.raise_parts(
        None,
        changes,
        namespace=page[0],
        source_uri=page[1],
        cause="source",
        section_key=DOCUMENT_KEY,
        section_path=(),
        section_sha256="",
        at=AT,
        mark_id="m1",
    )
    assert out is not None
    return out


@pytest.mark.asyncio
async def test_a_write_without_derived_from_reads_nothing(store: _Store) -> None:
    wave = LinkWave(ORG, AT)
    await link_effects.plan_links(
        wave, [_item(None)], store.marks, links_open=False, foreign=_foreign(store)
    )
    assert store.reads == [] and wave.to_plan().links == []


@pytest.mark.asyncio
async def test_a_rebuild_at_the_live_revision_closes_its_part_and_answers_it_cleared(
    store: _Store,
) -> None:
    edge = _edge("e1", A)
    store.edges = [edge]
    store.marks[PAGE] = [_source_mark(edge)]
    head = TargetHead(4, "h4", "-", False)
    wave = LinkWave(ORG, AT)
    await link_effects.plan_links(
        wave,
        [_item(LinkPlan((_source(A, 4, head),)))],
        store.marks,
        links_open=False,
        foreign=_foreign(store),
    )
    plan = wave.to_plan()
    (row,) = plan.links
    assert (row["edge_id"], row["target_revision"], row["state"]) == ("e1", 4, "live")
    assert (row["actor"], row["user_id"]) == ("human:ada", "ada")
    ((before, after),) = [(t.before, t.after) for t in plan.marks.transitions]
    assert before is not None and after.closed_at is not None
    assert [p["how"] for p in after.parts] == ["rebuilt"]
    outcome = wave.outcomes[PAGE]
    assert outcome.changed and [r.mark_id for r in outcome.marks_cleared] == ["m1"]
    assert outcome.marks_open == []
    assert store.reads == ["edges"]  # no part raised: whether it is replaced is unread


@pytest.mark.asyncio
async def test_an_older_revision_links_with_its_part_open(store: _Store) -> None:
    head = TargetHead(4, "h4", "-", False)
    wave = LinkWave(ORG, AT)
    await link_effects.plan_links(
        wave,
        [_item(LinkPlan((_source(A, 3, head),)))],
        store.marks,
        links_open=False,
        foreign=_foreign(store),
    )
    plan = wave.to_plan()
    (row,) = plan.links
    assert (row["state"], row["target_revision"], row["target_revision_now"]) == ("revised", 3, 4)
    (t,) = plan.marks.transitions
    assert t.before is None and t.after.cause == "source"
    assert [(p["key"], p["state"]) for p in t.after.parts] == [(row["edge_id"], "revised")]
    assert plan.marks.raised == 1


SHADOW_PAGE = (naming.shadow_of(NS), PAGE[1])  # a labelled page's address


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "label", [EpisodeLabel((9, ()), withheld=True), None], ids=["withheld", "no-episode"]
)
async def test_a_part_a_shadow_pages_rebuild_raises_goes_into_no_source_mark_its_head_does_not_serve(
    store: _Store, label: EpisodeLabel | None
) -> None:
    """Page B of set 7 in the derived shadow, built from A through edge e1, is rebuilt
    from A's revision 3 while A stands at 4, so e1's part is open. Over the page alone the
    rebuild opens it in a new source episode; with the open source mark m1 there, holding
    e1's part, whose episode B does not serve (withheld with set 9, or with no stored
    version), m1 closes `rebuilt` and the part opens the same new episode, which the
    outcome answers open. Fails when the part stays in m1 or goes into it, which no reader
    of B is served."""
    edge = _edge("e1", A, page=SHADOW_PAGE)
    head = TargetHead(4, "h4", "-", False)
    held = _source_mark(edge, page=SHADOW_PAGE)
    if label is not None:
        store.episodes[(ORG, *SHADOW_PAGE, "source", held.mark_id)] = (1, label)
    runs: list[tuple[Any, ...]] = []
    for marks_there in ([], [held]):
        store.edges = [edge]
        store.marks = {SHADOW_PAGE: list(marks_there)}
        item = LinkItem(
            key=SHADOW_PAGE,
            prior=_doc(namespace=SHADOW_PAGE[0], label_set_id=7),
            row=_doc(revision=3, sha="p3", namespace=SHADOW_PAGE[0], label_set_id=7),
            links=LinkPlan((_source(A, 3, head),)),
            actor="human:ada",
            channel="cli",
        )
        wave = LinkWave(ORG, AT)
        await link_effects.plan_links(
            wave, [item], store.marks, links_open=False, foreign=_foreign(store)
        )
        changes = wave.to_plan().marks.transitions
        opened = [(t.before, t.after) for t in changes if t.after.open]
        closed = [(t.before, t.after) for t in changes if not t.after.open]
        if marks_there:
            ((before, after),) = closed
            assert (before, [p["how"] for p in after.parts]) == (held, ["rebuilt"])
        else:
            assert closed == []
        runs.append((opened, [r.mark_id for r in wave.outcomes[SHADOW_PAGE].marks_open]))
    assert runs[0] == runs[1]
    (((before, after),), answered) = runs[0]
    assert before is None and answered == [after.mark_id]
    assert [(p["key"], p["state"]) for p in after.parts] == [("e1", "revised")]


# A shadow page's write over a source mark its head does not serve, and what it does to
# that mark (m1, built from the page's edges as live): `edges`, the edges stored; `sent`,
# the sources the write sends; `m1`, each of m1's parts with how it closes or, open, its
# state; `opens`, the states of the parts a new episode opens.
@dataclass(frozen=True)
class _ShadowWrite:
    edges: tuple[LinkRow, ...]
    sent: tuple[tuple[str, int, TargetHead], ...]
    m1: tuple[tuple[str, str], ...]
    opens: tuple[str, ...] = ()


_SHADOW_WRITES = {
    # built again from A's live text
    "rebuilt": _ShadowWrite(
        (_edge("e1", A, page=SHADOW_PAGE),),
        ((A, 4, TargetHead(4, "h4", "-", False)),),
        (("e1", "rebuilt"),),
    ),
    # A no longer sent
    "source_dropped": _ShadowWrite(
        (_edge("e1", A, page=SHADOW_PAGE),), (), (("e1", "source_dropped"),)
    ),
    # A no longer sent, and source `kb/b.md` sent at an older revision than its head's
    "dropped-beside-a-raise": _ShadowWrite(
        (_edge("e1", A, page=SHADOW_PAGE),),
        ((B, 2, TargetHead(3, "h3", "-", False)),),
        (("e1", "source_dropped"),),
        ("revised",),
    ),
    # A sent again at the revision e1 names, whose text its head holds again: nothing opens
    "returned": _ShadowWrite(
        (_edge("e1", A, page=SHADOW_PAGE, state="revised", target_revision_now=4),),
        ((A, 3, TargetHead(5, "h3", "-", False)),),
        (("e1", "returned"),),
    ),
    # A no longer sent, C sent as e3 names it (left as it is), and `kb/b.md` at an older
    # revision: m1 closes e1's part `source_dropped` and the rest `rebuilt`
    "two-parts-beside-a-raise": _ShadowWrite(
        (
            _edge("e1", A, page=SHADOW_PAGE, state="revised", target_revision_now=4),
            _edge("e3", C, page=SHADOW_PAGE, state="revised", target_revision_now=4),
        ),
        ((C, 3, TargetHead(4, "h4", "-", False)), (B, 2, TargetHead(3, "h3", "-", False))),
        (("e1", "source_dropped"), ("e3", "rebuilt")),
        ("revised",),
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "label", [EpisodeLabel((9, ()), withheld=True), None], ids=["withheld", "no-episode"]
)
@pytest.mark.parametrize("case", list(_SHADOW_WRITES))
async def test_a_shadow_pages_write_closes_the_parts_of_a_source_mark_its_head_does_not_serve(
    store: _Store, monkeypatch: pytest.MonkeyPatch, label: EpisodeLabel | None, case: str
) -> None:
    """Page B of set 7 in the derived shadow, built from its sources through its edges,
    whose parts are open in the source mark m1, whose episode B does not serve (withheld
    with set 9, or with no stored version). Its parts close as any other mark's: `rebuilt`
    when the write builds B again from a source's live text, `source_dropped` when it
    drops the source. A part that opens beside them goes into a new episode, and the rest
    of m1 closes `rebuilt`; a return, which opens nothing, takes its state in m1, which
    stays open. A caller not served m1 is answered as over the page with no source mark,
    the other mark versions and the edges written are the same, and the wave reads m1's
    label only when a part opens. Fails when a part of m1 stays open, closes otherwise,
    m1 closes for a raise that opens nothing, or a return reads its label."""
    monkeypatch.setattr(link_effects, "_new_edge_id", lambda: "e2")  # the same in each run
    w = _SHADOW_WRITES[case]
    held = _source_mark(
        *(_edge(e["edge_id"], e["target_uri"], page=SHADOW_PAGE) for e in w.edges),
        page=SHADOW_PAGE,
    )
    if label is not None:
        store.episodes[(ORG, *SHADOW_PAGE, "source", held.mark_id)] = (1, label)
    runs: list[tuple[Any, ...]] = []
    for marks_there in ([], [held]):
        store.edges, store.reads = list(w.edges), []
        store.marks = {SHADOW_PAGE: list(marks_there)}
        sources = tuple(_source(uri, rev, head, i) for i, (uri, rev, head) in enumerate(w.sent))
        item = LinkItem(
            key=SHADOW_PAGE,
            prior=_doc(namespace=SHADOW_PAGE[0], label_set_id=7),
            row=_doc(revision=3, sha="p3", namespace=SHADOW_PAGE[0], label_set_id=7),
            links=LinkPlan(sources),
            actor="human:ada",
            channel="cli",
        )
        wave = LinkWave(ORG, AT)
        await link_effects.plan_links(
            wave, [item], store.marks, links_open=False, foreign=_foreign(store)
        )
        plan = wave.to_plan()
        m1 = [t.after for t in plan.marks.transitions if t.after.mark_id == held.mark_id]
        if marks_there:
            (after,) = m1
            parts = [
                (p["key"], p["state"] if p["closed_at"] is None else p["how"]) for p in after.parts
            ]
            assert (after.open, parts) == (case == "returned", list(w.m1))
        answer = document_effects._merged(AnchorOutcome(), wave.outcomes[SHADOW_PAGE])
        answer = answer.without(frozenset({held.mark_id}))
        others = [(t.before, t.after) for t in plan.marks.transitions if t.after not in m1]
        edges = sorted((r["edge_id"], r["state"], r["tombstoned_at"]) for r in plan.links)
        runs.append((answer, others, edges, store.reads))
    assert runs[1][:3] == runs[0][:3]
    assert runs[1][3] == runs[0][3] + (["labels"] if w.opens else [])
    opened = [after for _, after in runs[0][1]]
    assert [[p["state"] for p in m.parts] for m in opened] == ([list(w.opens)] if w.opens else [])


class _Waves:
    """`for_each_claimed_wave` holding every document but `busy`, each wave's plan kept."""

    def __init__(self, busy: frozenset[tuple[str, str]] = frozenset()) -> None:
        self.busy = busy
        self.waves: list[list[tuple[str, str]]] = []
        self.plans: list[WavePlan] = []
        self.focused: list[tuple[str, str]] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def for_each(
            org: str,
            docs: Any,
            plan: Callable[[list[tuple[str, str]]], Awaitable[WavePlan]],
            *,
            wave_max: int,
        ) -> list[tuple[str, str]]:
            wanted = sorted(set(docs))
            busy = [d for d in wanted if d in self.busy]
            for i in range(0, len(wanted), wave_max):
                held = [d for d in wanted[i : i + wave_max] if d not in self.busy]
                self.waves.append(held)
                self.plans.append(await plan(held))
            return busy

        async def focus(org: str, *, documents: Any) -> None:
            self.focused += list(documents)

        monkeypatch.setattr(mark_writes, "for_each_claimed_wave", for_each)
        monkeypatch.setattr(anchor_reconcile, "focus", focus)


@pytest.mark.asyncio
async def test_two_effects_on_one_page_compose_into_one_version(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = _edge("e1", A), _edge("e2", B)
    store.edges = [a, b]
    waves = _Waves()
    waves.install(monkeypatch)
    effects = {
        PAGE: [
            ObserveEdges(frozenset({"e1"}), {"e1": TargetHead(4, "h4", "-", False)}),
            ObserveEdges(frozenset({"e2"}), {"e2": TargetHead(5, "h5", "-", True)}),
        ]
    }
    result = await link_effects.write_effects(ORG, effects, actor=marks.WORKER_ACTOR, judged=False)
    (plan,) = waves.plans
    assert {(r["edge_id"], r["state"]) for r in plan.links} == {
        ("e1", "revised"),
        ("e2", "deleted"),
    }
    (t,) = plan.marks.transitions
    assert sorted((p["key"], p["state"]) for p in t.after.parts) == [
        ("e1", "revised"),
        ("e2", "deleted"),
    ]
    assert (result.written, result.raised, result.left, result.busy) == (1, 2, 0, 0)
    assert waves.focused == []


@pytest.mark.asyncio
async def test_effects_past_the_inline_limit_or_kept_by_another_holder_go_to_the_reconcile(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    pages = [(NS, f"kb/p{i:03}.md") for i in range(150)]
    store.edges = [_edge(f"e{i}", A, page) for i, page in enumerate(pages)]
    waves = _Waves(busy=frozenset({pages[7]}))
    waves.install(monkeypatch)
    head = TargetHead(4, "h4", "-", False)
    effects = {
        p: [ObserveEdges(frozenset({f"e{i}"}), {f"e{i}": head})] for i, p in enumerate(pages)
    }
    result = await link_effects.write_effects(ORG, effects, actor=marks.WORKER_ACTOR, judged=False)
    assert [len(w) for w in waves.waves] == [99]
    assert (result.left, result.busy, result.written) == (50, 1, 99)
    assert waves.focused == pages[100:] + [pages[7]]


@pytest.mark.asyncio
async def test_an_observation_of_a_page_that_is_not_live_is_skipped(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.edges = [_edge("e1", A)]
    store.dead = {PAGE}
    waves = _Waves()
    waves.install(monkeypatch)
    effects = {PAGE: [ObserveEdges(frozenset({"e1"}), {"e1": TargetHead(4, "h4", "-", False)})]}
    result = await link_effects.write_effects(ORG, effects, actor=marks.WORKER_ACTOR, judged=False)
    assert waves.plans[0].links == [] and result.written == 0


@pytest.mark.asyncio
async def test_an_observation_of_a_page_a_live_document_replaces_is_skipped(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.edges = [_edge("e1", A), _replaces_edge("r1", (NS, "kb/new.md"), PAGE)]
    waves = _Waves()
    waves.install(monkeypatch)
    effects = {PAGE: [ObserveEdges(frozenset({"e1"}), {"e1": TargetHead(4, "h4", "-", False)})]}
    result = await link_effects.write_effects(ORG, effects, actor=marks.WORKER_ACTOR, judged=False)
    assert waves.plans[0].links == [] and waves.plans[0].marks.transitions == []
    assert result.written == 0


@pytest.mark.asyncio
async def test_a_new_revision_observes_the_pages_built_from_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reindex over a title edit holds the hash the edit wrote and still differs from
    what a page used, so every new revision is observed; an edit that keeps the revision
    observes nothing."""
    named: list[Any] = []

    async def naming(org: str, targets: Any, *, kind: str, limit: int) -> list[LinkRow]:
        named.append(sorted(targets))
        return [_edge("e1", A)]

    monkeypatch.setattr(document_links, "naming", naming)
    source = LinkItem(
        key=(NS, A),
        prior=_doc(A, revision=3, sha="h3"),
        row=_doc(A, revision=4, sha="h4"),
        links=None,
        actor="human:ada",
        channel="cli",
    )
    reindexed = LinkItem(
        key=(NS, B),
        prior=_doc(B, revision=3, sha="t3"),
        row=_doc(B, revision=4, sha="t3"),
        links=None,
        actor="human:ada",
        channel="cli",
    )
    retitled = LinkItem(
        key=(NS, "kb/c.md"),
        prior=_doc("kb/c.md", revision=3, sha="c3"),
        row=_doc("kb/c.md", revision=3, sha="t3"),
        links=None,
        actor="human:ada",
        channel="cli",
    )
    effects = await link_effects.source_changes(ORG, [source, reindexed, retitled])
    assert named == [[(NS, A), (NS, B)]]
    assert effects == {
        PAGE: [ObserveEdges(frozenset({"e1"}), {"e1": TargetHead(4, "h4", "ada", False)})]
    }


@pytest.mark.asyncio
async def test_a_first_write_of_an_address_reads_no_pages_built_from_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No edge names an address that never held a document, so adding one reads nothing;
    a document written over a deleted one came back, and its pages are observed."""
    named: list[Any] = []

    async def naming(org: str, targets: Any, *, kind: str, limit: int) -> list[LinkRow]:
        named.append(sorted(targets))
        return []

    monkeypatch.setattr(document_links, "naming", naming)
    added = LinkItem((NS, A), None, _doc(A), None, "human:ada", "cli")
    assert await link_effects.source_changes(ORG, [added]) == {} and named == []
    back = LinkItem((NS, B), _doc(B, superseded_at=AT), _doc(B), None, "human:ada", "cli")
    await link_effects.source_changes(ORG, [added, back])
    assert named == [[(NS, B)]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("inert", "written"),
    [
        ("end", [("e1", "live", True), ("e2", "live", True)]),
        ("revive", [("e2", "revised", False)]),
        ("ended", []),
    ],
)
async def test_a_write_over_a_deleted_page_ends_the_edges_it_left_unless_it_restores_it(
    store: _Store, inert: link_effects.InertEdges, written: list[tuple[str, str, bool]]
) -> None:
    """A delete leaves the page's edges live and inert. A restore observes them again, a
    move ended them when it carried its own, and any other write that sends no
    derived_from is a new document, which names no source: they end."""
    store.edges = [_edge("e1", A), _edge("e2", B)]
    store.heads = {
        (NS, A): TargetHead(3, "h3", "-", False),
        (NS, B): TargetHead(4, "h4", "-", False),
    }
    item = replace(_item(None, prior=_doc(superseded_at=AT)), inert_edges=inert)
    wave = LinkWave(ORG, AT)
    await link_effects.plan_links(
        wave, [item], store.marks, links_open=False, foreign=_foreign(store)
    )
    rows = wave.to_plan().links
    assert [(r["edge_id"], r["state"], r["tombstoned_at"] == AT) for r in rows] == written


@pytest.mark.asyncio
async def test_a_moved_page_carries_its_edges_under_new_ids_and_its_new_identity(
    store: _Store,
) -> None:
    store.edges = [_edge("e1", A), _edge("e2", B)]
    dst = _doc("kb/moved.md", namespace="team", user_id="-", agent="bot")
    rows, ids = await link_effects.carry_on_move(
        _doc(), dst, actor="human:ada", at=AT, rests_on=True
    )
    assert store.sequential == [True]  # a replica behind would carry a stale version
    assert sorted(ids) == ["e1", "e2"] and len(set(ids.values())) == 2
    for row in rows:
        old = next(e for e in store.edges if ids[e["edge_id"]] == row["edge_id"])
        assert (row["namespace"], row["source_uri"]) == ("team", "kb/moved.md")
        assert (row["user_id"], row["agent"], row["actor"]) == ("-", "bot", "human:ada")
        kept = ("target_namespace", "target_uri", "target_key", "target_revision", "state")
        assert {k: row[k] for k in kept} == {k: old[k] for k in kept}  # type: ignore[literal-required]


@pytest.mark.asyncio
async def test_a_page_moved_away_and_back_holds_one_edge_per_source(store: _Store) -> None:
    """The address a page returns to still holds the edges it left there, live and inert
    with the deleted document: the move ends them, so the page does not name each source
    twice and observe it twice."""
    store.edges = [_edge("e1", A), _edge("e2", B)]
    away = _doc(namespace="team")
    for src, dst in ((_doc(), away), (away, _doc())):
        rows, _ = await link_effects.carry_on_move(
            src, dst, actor="human:ada", at=AT, rests_on=True
        )
        await document_links.insert(rows)
    live = [e for e in store.edges if e["tombstoned_at"] is None]
    back = [e for e in live if (e["namespace"], e["source_uri"]) == PAGE]
    assert sorted(e["target_uri"] for e in back) == [A, B]
    assert {e["edge_id"] for e in back}.isdisjoint({"e1", "e2"})
    ended = [store.edge(eid) for eid in ("e1", "e2")]
    assert all((e["tombstoned_at"], e["actor"]) == (AT, "human:ada") for e in ended)


@pytest.mark.asyncio
async def test_source_parts_are_named_as_their_reader_may_know_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = {
        "e1": _edge("e1", A),
        "e2": _edge("e2", B),
        "e3": _edge("e3", "kb/gone.md", target_key=0, target_uri="", target_namespace=""),
    }

    async def readable(org: str, targets: Any) -> set[tuple[str, str]]:
        return {(NS, A)} & set(targets)

    monkeypatch.setattr(link_targets, "readable", readable)
    ref = MarkRef(mark_id="m1", section="", cause="source", parts=["e1", "e2", "e3", "e4"])
    code = MarkRef(mark_id="m2", section="s1", cause="code", parts=["src/a.py#f"])
    ((named, kept),) = await link_effects.named(ORG, [(PAGE, [ref, code])], {PAGE: rows})
    assert named.parts == [
        f"knowledge:{NS}/{A}",
        link_effects.UNREADABLE,
        link_effects.UNAVAILABLE,
        link_effects.UNAVAILABLE,
    ]
    assert kept == code


HEAD4 = TargetHead(4, "h4", "-", False)
ADA = ("human:ada", "cli")  # a person's write: actor, channel


def _pages(n: int, stem: str = "p") -> list[tuple[str, str]]:
    return [(NS, f"kb/{stem}{i:03}.md") for i in range(n)]


def _revised(uri: str = A) -> LinkItem:
    """A write of other text over the source's revision 3."""
    return LinkItem(
        (NS, uri), _doc(uri, revision=3, sha="h3"), _doc(uri, revision=4, sha="h4"), None, *ADA
    )


def _claim(doc: tuple[str, str]) -> str:
    return source_claims.claim_name(ORG, *doc)


@pytest.mark.asyncio
async def test_effects_insert_once_per_table_per_wave(store: _Store) -> None:
    """A source with 250 pages built from it: one reverse read, one claim wave of 100
    that inserts each table once while it holds those claims, the other 150 left to the
    reconcile."""
    pages = _pages(250)
    store.edges = [_edge(f"e{i}", A, page) for i, page in enumerate(pages)]
    effects = await link_effects.source_changes(ORG, [_revised()])
    result = await link_effects.write_effects(ORG, effects, actor=marks.WORKER_ACTOR, judged=False)
    assert store.reads.count("naming derived_from") == 1
    (take,) = store.leases.taken()
    assert take == sorted(_claim(p) for p in pages[:100])
    (wave,) = store.waves()
    assert len(wave) <= 4 and len({i.table for i in wave}) == len(wave)
    assert {i.held for i in wave} == {frozenset(take)}
    assert (result.written, result.raised, result.left, result.busy) == (100, 100, 150, 0)
    assert store.focused == pages[100:]


@pytest.mark.asyncio
async def test_bulk_add_source_and_its_page(store: _Store) -> None:
    """A route holding a source and the page built from it marks the page under its own
    claim: the effect is planned without a take, so it raises no ClaimNested."""
    store.edges = [_edge("e1", A)]
    async with source_claims.holding_sources(ORG, NS, [A, PAGE[1]]):
        effects = await link_effects.source_changes(ORG, [_revised()])
        result = await link_effects.write_effects(ORG, effects, actor="human:ada", judged=True)
    assert len(store.leases.takes) == 1  # the route's own
    assert (result.written, result.raised, result.busy) == (1, 1, 0)
    assert store.edge("e1")["state"] == "revised"
    assert store.source_parts(PAGE) == [("e1", "revised")]
    assert all(_claim(PAGE) in i.held for i in store.inserts)


@pytest.mark.asyncio
async def test_bulk_delete_pages_built_from_each_other(store: _Store) -> None:
    """Two pages built from each other, deleted by one route: the effect on each is
    planned under the route's claim and skipped (it is not live); a live page built from
    one of them is marked under a claim of its own."""
    one, two, live = (NS, "kb/one.md"), (NS, "kb/two.md"), (NS, "kb/live.md")
    store.edges = [_edge("e1", two[1], one), _edge("e2", one[1], two), _edge("e3", one[1], live)]
    store.dead = {one, two}
    deleted = [LinkItem(k, _doc(k[1], revision=3, sha="h3"), None, None, *ADA) for k in (one, two)]
    async with source_claims.holding_sources(ORG, NS, [one[1], two[1]]):
        effects = await link_effects.source_changes(ORG, deleted)
        result = await link_effects.write_effects(ORG, effects, actor="human:ada", judged=True)
    assert sorted(effects) == [live, one, two]
    assert store.leases.taken()[1:] == [[_claim(live)]]
    assert result.written == 1
    assert (store.edge("e1")["state"], store.edge("e2")["state"]) == ("live", "live")
    assert store.source_parts(live) == [("e3", "deleted")]


def _no_anchoring(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each document's own anchoring plans nothing: these tests read only its links."""

    async def plan(ctx: WriteContext, at: datetime, *_: Any) -> RevisionPlan:
        return RevisionPlan(ctx.namespace, ctx.source_uri, [], None, AnchorOutcome())

    monkeypatch.setattr(document_effects, "_plan", plan)


@pytest.mark.document_anchors
@pytest.mark.asyncio
async def test_bulk_add_of_150_with_a_cross_wave_dependant(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 150-entry load runs its effects in two waves; entry 120, built from entry 5 whose
    text changes, is marked by the first wave under the load's own claim: no take, no
    ClaimNested (which a wave raises rather than defers)."""
    _no_anchoring(monkeypatch)
    keys = _pages(150, "e")
    store.edges = [_edge("e1", keys[5][1], keys[120])]
    ctxs = [
        WriteContext(
            ORG,
            NS,
            uri,
            "knowledge.bulk_add",
            "human:ada",
            _doc(uri, revision=3, sha="h3"),
            _doc(uri, revision=4, sha="h4" if i == 5 else "h3"),  # the others reindex
        )
        for i, (_, uri) in enumerate(keys)
    ]
    async with source_claims.holding_sources(ORG, NS, [uri for _, uri in keys]):
        await document_effects.after_publish_many(ctxs)
    assert len(store.leases.takes) == 1
    assert store.edge("e1")["state"] == "revised"
    assert store.source_parts(keys[120]) == [("e1", "revised")]


@pytest.mark.document_anchors
@pytest.mark.asyncio
async def test_bulk_delete_of_150_with_a_cross_wave_dependant(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 150-page delete of pages built from each other: entries 5 and 120 fall in two
    waves, and each wave's effect on the other is planned under the delete's own claim
    and skipped (neither is live); a live page built from entry 130 is marked deleted."""
    _no_anchoring(monkeypatch)
    keys, live = _pages(150, "e"), (NS, "kb/live.md")
    store.edges = [
        _edge("e1", keys[5][1], keys[120]),
        _edge("e2", keys[120][1], keys[5]),
        _edge("e3", keys[130][1], live),
    ]
    store.dead = set(keys)
    ctxs = [
        WriteContext.deleted(
            _doc(uri, revision=3, sha="h3"), route="knowledge.bulk_delete", actor="human:ada"
        )
        for _, uri in keys
    ]
    async with source_claims.holding_sources(ORG, NS, [uri for _, uri in keys]):
        await document_effects.after_publish_many(ctxs)
    assert store.leases.taken()[1:] == [[_claim(live)]]
    assert (store.edge("e1")["state"], store.edge("e2")["state"]) == ("live", "live")
    assert store.source_parts(live) == [("e3", "deleted")]


# A document a caller of `docs` alone cannot read: one stored in the derived shadow under
# label set 9, which the caller does not hold, and one in a namespace it holds no grant on.
_HIDDEN = {"shadow": SHADOW_PAGE, "namespace": ("ops", PAGE[1])}
# Every read and insert of `_Store`, and the reads `_hidden_world` adds: the namespaces
# that declare a replaces edge, and the label read of a shadow page's head.
_STORE_CALLS: tuple[tuple[object, str], ...] = (
    (document_links, "of_documents"),
    (document_links, "naming"),
    (document_links, "declaring_namespaces"),
    (document_links, "insert"),
    (document_marks, "open_of_documents"),
    (document_marks, "open_rows_of_documents"),
    (document_marks, "open_key_versions"),
    (document_marks, "episode_labels"),
    (document_marks, "insert"),
    (document_parses, "records"),
    (document_parses, "text_stamps"),
    (document_parses, "insert"),
    (document_anchors, "insert"),
    (link_targets, "document_heads"),
    (link_targets, "heads"),
    (anchor_reconcile, "focus"),
    (documents_repo, "mark_label_heads"),
)


def _hidden_world(store: _Store, monkeypatch: pytest.MonkeyPatch, page: tuple[str, str]) -> None:
    """`store`'s world with no anchoring, the namespaces that declare a live replaces edge
    read from its edges, which a caller's judged read of the edges takes first
    (`link_targets.replacing`), `page`'s head of set 9 as a shadow wave's label read finds
    it, and each of `_STORE_CALLS` noting one statement on the bound work as the client
    notes its summary (`ch_request_cost.note_result_summary`): the rows it answers, 100
    bytes a row. An insert handed no rows notes none, as the stores send none for it. The
    declaring namespaces stay out of `_Store.install`: a world that holds its edges
    elsewhere takes the `store` fixture and reads the real ones."""
    _no_anchoring(monkeypatch)

    async def declaring_namespaces(org: str, targets: Any, *, kind: str, **_: Any) -> set[str]:
        wanted = set(targets)
        return {
            e["namespace"]
            for e in store.edges
            if e["tombstoned_at"] is None
            and e["kind"] == kind
            and (e["target_namespace"], e["target_uri"]) in wanted
        }

    monkeypatch.setattr(document_links, "declaring_namespaces", declaring_namespaces)

    async def label_heads(org: str, ns: str, uris: list[str], **_: Any) -> dict[str, Any]:
        head: dict[str, Any] = {
            "version": 2,
            "superseded_at": None,
            "content_sha256": "p2",
            "label_set_id": 9,
            "reach_removed": [],
        }
        return {u: {"source_uri": u, **head} for u in uris if (ns, u) == page}

    monkeypatch.setattr(documents_repo, "mark_label_heads", label_heads)
    for owner, name in _STORE_CALLS:
        monkeypatch.setattr(owner, name, _noting(getattr(owner, name), name))


def _noting(call: Callable[..., Awaitable[Any]], name: str) -> Callable[..., Awaitable[Any]]:
    async def noted(*args: Any, **kwargs: Any) -> Any:
        out = await call(*args, **kwargs)
        if name == "insert" and not args[-1]:
            return out  # nothing to write: the store sends no statement
        rows = len(out) if isinstance(out, list | dict | set) else 0
        request_work.note_ch_summary(
            {"read_rows": rows, "read_bytes": 100 * rows, "elapsed_ns": 1_000_000}
        )
        return out

    return noted


def _source_write() -> WriteContext:
    """A person's write of A's revision 4 over its revision 3, which changed its text."""
    prior, row = _doc(A, revision=3, sha="h3"), _doc(A, revision=4, sha="h4")
    return WriteContext(ORG, NS, A, "knowledge.upsert", "human:ada", prior, row)


async def _in_request(write: WriteContext) -> SimpleNamespace:
    """`write`'s effects in an HTTP request of a writer of `docs` alone, in a task of its
    own so the request's notes stay out of the test's context: the write's answer
    (`out`), and what it left on the request (`left`): the `Server-Timing` of its
    statements, rows and bytes, the figures of its ledger row, what it noted as served,
    the platform grants kept for the call, its degradation notes, whether its answer is
    the server's and whether it read a mirror."""

    async def bound() -> SimpleNamespace:
        bag = request_work.RequestWork()
        degradations.begin()
        with (
            request_work.http_owner({}),
            request_work.bind(bag),
            ch.query_tag("knowledge.upsert req-1"),
            acting_as(principal("writer", namespaces=(NS,))),
            request_work.collect_served() as served,
        ):
            (out,) = await document_effects.after_publish_many([write])
            ledger = {
                k: v
                for k, v in event_args.request_work_columns(bag).items()
                if k.startswith(("out_ch_", "out_pg_"))
            }
            left = (
                server_timing_header(5, narrowed=False),
                ledger,
                served,
                request_work.take_platform_access(),
                degradations.current(),
                fail_closed.answered_unverified(),
                bag.mirror_marked,
            )
        return SimpleNamespace(out=out, left=left)

    return await asyncio.create_task(bound())


@pytest.mark.document_anchors
@pytest.mark.asyncio
@pytest.mark.parametrize("hidden", list(_HIDDEN))
async def test_a_writes_counted_work_is_the_same_whatever_pages_it_cannot_read_are_built_from_it(
    store: _Store, monkeypatch: pytest.MonkeyPatch, hidden: str
) -> None:
    """A writer of `docs` alone writes A's revision 4 in an HTTP request, once with no page
    built from A and once with a page it cannot read built from A through edge e1
    (`hidden`), which the write marks (its part `revised`). Both writes answer the same
    and leave the same on the request: the statements, rows and bytes in its
    `Server-Timing` and ledger row, and its served, platform-access, degradation,
    unverified and mirror notes. Fails when the reverse read of the pages built from A,
    or the claim wave that marks a page, counts on the request."""
    page = _HIDDEN[hidden]
    _hidden_world(store, monkeypatch, page)
    runs: list[SimpleNamespace] = []
    for built in (False, True):
        store.edges = [_edge("e1", A, page)] if built else []
        store.marks = {}
        runs.append(await _in_request(_source_write()))
        assert store.source_parts(page) == ([("e1", "revised")] if built else [])
    assert runs[0].out == runs[1].out
    assert runs[0].left == runs[1].left


@pytest.mark.document_anchors
@pytest.mark.asyncio
async def test_the_effects_on_pages_leave_no_fact_in_the_requests_memos_and_mark_what_they_could_not_verify(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The writer of `docs` writes A in an HTTP request, and the effect on the shadow page
    built from A learns a fact into a memo of the request and into one bound to its
    principal, and meets a check it could not verify. After the write neither memo holds
    the fact, so no later read of the request skips a statement for what a page the caller
    cannot read decided, and the request is marked as answered unverified. Fails when the
    effects fill the request's memos or its principal's, or hide the unverified check from
    the request."""
    _hidden_world(store, monkeypatch, SHADOW_PAGE)
    store.edges = [_edge("e1", A, SHADOW_PAGE)]
    document_heads = link_targets.document_heads

    async def learning(org: str, docs: Any, **kwargs: Any) -> Any:
        request_work.memo("probe")["fact"] = True
        namespace_labels.principal_memo("probe")["fact"] = True
        fail_closed.note_answered_unverified()
        return await document_heads(org, docs, **kwargs)

    monkeypatch.setattr(link_targets, "document_heads", learning)
    bag = request_work.RequestWork()

    async def write() -> tuple[Any, ...]:
        # in this task's copy of the context, with the memos a request binds its caller
        context.set_current_auth(principal("writer", namespaces=(NS,)))
        (out,) = await document_effects.after_publish_many([_source_write()])
        return out, request_work.memo("probe"), namespace_labels.principal_memo("probe")

    with request_work.http_owner({}), request_work.bind(bag), ch.query_tag("knowledge.upsert r"):
        out, *learned = await asyncio.create_task(write())
    assert store.source_parts(SHADOW_PAGE) == [("e1", "revised")]
    assert not out.deferred
    assert (learned, bag.answered_unverified) == ([{}, {}], True)


@pytest.mark.document_anchors
@pytest.mark.asyncio
async def test_a_failed_naming_read_answers_sources_unavailable_and_keeps_the_write(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The write is stored and its edges written: a failed read of what the caller may
    know of its sources names each part `source:unavailable` instead of failing it."""
    _no_anchoring(monkeypatch)
    edge = _edge("e1", A)
    store.edges = [edge]
    store.marks[PAGE] = [_source_mark(edge)]

    async def unread(org: str, targets: Any) -> set[tuple[str, str]]:
        raise ConnectionError("the authz read was cut off")

    monkeypatch.setattr(link_targets, "readable", unread)
    item = _item(LinkPlan((_source(A, 4, HEAD4),)))
    ctx = WriteContext(ORG, NS, PAGE[1], "knowledge.upsert", "human:ada", item.prior, item.row)
    (outcome,) = await document_effects.after_publish_many([replace(ctx, links=item.links)])
    assert [r.parts for r in outcome.marks_cleared] == [[link_effects.UNAVAILABLE]]
    assert store.edge("e1")["target_revision"] == 4


@pytest.mark.document_anchors
@pytest.mark.asyncio
async def test_a_rebuild_reads_its_page_s_open_marks_once(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wave's one read of its documents' open marks serves their anchoring plans and
    their link plan."""
    _no_anchoring(monkeypatch)
    edge = _edge("e1", A)
    store.edges = [edge]
    store.marks[PAGE] = [_source_mark(edge)]

    async def readable(org: str, found: Any) -> set[tuple[str, str]]:
        return set(found)

    monkeypatch.setattr(link_targets, "readable", readable)
    item = _item(LinkPlan((_source(A, 4, HEAD4),)))
    ctx = WriteContext(ORG, NS, PAGE[1], "knowledge.upsert", "human:ada", item.prior, item.row)
    (outcome,) = await document_effects.after_publish_many([replace(ctx, links=item.links)])
    assert [r.mark_id for r in outcome.marks_cleared] == ["m1"]
    assert store.reads.count("marks") == 1


@pytest.mark.document_anchors
@pytest.mark.asyncio
async def test_a_text_write_without_derived_from_answers_the_open_source_mark(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page built from sources holds its source mark without any anchor: a write of new
    text that sends no derived_from (a quick write, which plans no links) lists the mark
    open with its part named by the source, and changes neither the mark nor the edge."""
    from server.knowledge.app.document_rules import NamespaceAnchorRules

    async def rules(org: str, ns: str) -> NamespaceAnchorRules:
        return NamespaceAnchorRules()

    async def targets(org: str, repo_ids: Any) -> dict[str, Any]:
        return {}

    async def readable(org: str, found: Any) -> set[tuple[str, str]]:
        return set(found)

    monkeypatch.setattr(anchoring, "anchor_rules_of", rules)
    monkeypatch.setattr(anchoring, "anchor_targets", targets)
    monkeypatch.setattr(anchoring, "trunk_namespace_of", lambda org, ns: "")
    monkeypatch.setattr(link_targets, "readable", readable)
    edge = _edge("e1", A)
    store.edges = [edge]
    store.marks[PAGE] = [_source_mark(edge)]
    prior, row = _doc(), _doc(revision=3, sha="p3", content="# Page\n\nEdited.\n")
    ctx = WriteContext(ORG, NS, PAGE[1], "knowledge.upsert", "human:ada", prior, row)
    (outcome,) = await document_effects.after_publish_many([ctx])
    assert outcome.marks_cleared == []
    assert [(r.mark_id, r.section, r.cause, r.parts) for r in outcome.marks_open] == [
        ("m1", "", "source", [f"knowledge:{NS}/{A}"])
    ]
    assert store.source_parts(PAGE) == [("e1", "revised")]
    assert {i.table for i in store.inserts} == {"loom.document_parses"}


OLD = (NS, "kb/old.md")


def _replaces_edge(edge_id: str, declaring: tuple[str, str], target: tuple[str, str]) -> LinkRow:
    return document_links.link_row(
        org=ORG,
        namespace=declaring[0],
        source_uri=declaring[1],
        kind="replaces",
        edge_id=edge_id,
        declared_by="frontmatter",
        target_namespace=target[0],
        target_uri=target[1],
        target_key=rules.target_key(ORG, *target),
        target_user_id="-",
    )


def _code_mark(doc: tuple[str, str] = OLD) -> Mark:
    change = marks.PartChange(
        key="a1",
        kind="symbol",
        channel="declared",
        declared="billing.charge",
        state="changed",
        change_kind="body",
        commit="c2",
        author="bob",
        place=None,
        was=None,
        repo_id="r1",
        code_namespace="code-billing",
    )
    out = marks.raise_parts(
        None,
        [change],
        namespace=doc[0],
        source_uri=doc[1],
        cause="code",
        section_key="s1",
        section_path=("Billing",),
        section_sha256="x",
        at=AT,
        mark_id="m2",
    )
    assert out is not None
    return out


def _replaced(uri: str = OLD[1]) -> link_targets.ResolvedTarget:
    head = TargetHead(2, "h2", "-", False)
    return link_targets.ResolvedTarget(0, NS, uri, rules.target_key(ORG, NS, uri), head, uri)


@pytest.mark.asyncio
async def test_a_new_replaces_link_closes_every_open_mark_of_its_target_naming_the_edge(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    edge = _edge("e1", A, OLD)
    store.edges = [edge]
    store.marks[OLD] = [_source_mark(edge, page=OLD), _code_mark()]
    wave = LinkWave(ORG, AT)
    await link_effects.plan_links(
        wave,
        [_item(LinkPlan(None, (_replaced(),)))],
        store.marks,
        links_open=False,
        foreign=_foreign(store),
    )
    (row,) = wave.to_plan().links
    assert (row["kind"], row["declared_by"], row["target_uri"]) == ("replaces", "field", OLD[1])
    ((effect,),) = wave.effects.values()
    assert isinstance(effect, link_effects.CloseReplaced) and effect.edge_id == row["edge_id"]
    store.edges.append(row)  # the wave's insert
    waves = _Waves()
    waves.install(monkeypatch)
    result = await link_effects.write_effects(ORG, wave.effects, actor="human:ada", judged=True)
    (plan,) = waves.plans
    closed = {t.after.cause: t.after for t in plan.marks.transitions}
    assert sorted(closed) == ["code", "source"]
    for m in closed.values():
        assert m.closed_at is not None and m.closed_by == "human:ada"
        assert {(p["how"], p["replaced_edge"]) for p in m.parts} == {("replaced", row["edge_id"])}
    assert result.closed == 2


@pytest.mark.asyncio
async def test_a_replaced_document_whose_link_ended_keeps_its_marks(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.marks[OLD] = [_code_mark()]
    close = marks.Close(
        how="replaced", by="human:ada", by_kind="person", channel="cli", at=AT, replaced_edge="r9"
    )
    waves = _Waves()
    waves.install(monkeypatch)
    effects = {OLD: [link_effects.CloseReplaced("r9", close)]}
    result = await link_effects.write_effects(ORG, effects, actor="human:ada", judged=True)
    assert waves.plans[0].marks.transitions == [] and result.closed == 0


@pytest.mark.document_anchors
@pytest.mark.asyncio
@pytest.mark.parametrize("hidden", list(_HIDDEN))
async def test_a_writes_counted_work_is_the_same_whatever_hidden_documents_replace_its_target(
    store: _Store, monkeypatch: pytest.MonkeyPatch, hidden: str
) -> None:
    """A writer of `docs` alone writes kb/new.md in an HTTP request while kb/old.md holds an
    open code mark, in three worlds: its `replaces` is sent empty, so it replaces nothing
    and closes nothing; it names kb/old.md, which no other document replaces; or it names
    kb/old.md, which a document the writer cannot read (`hidden`) replaces too through
    edge r9. The two writes that name kb/old.md close its mark, answer the same and leave
    the same on the request: the statements, rows and bytes in its `Server-Timing` and
    ledger row, and its served, platform-access, degradation, unverified and mirror notes.
    They count one statement more than the empty `replaces`, the insert of kb/new.md's own
    new edge, and leave the rest as it does. The empty `replaces` reads the edges of
    kb/new.md as the others do, which a write that sends no `replaces` skips. Fails when
    the claim wave that closes kb/old.md's marks counts on the request: the closes share
    claim waves with the effects on pages built from the write's documents, which can
    include pages the writer may not read."""
    replacer = _HIDDEN[hidden]
    _hidden_world(store, monkeypatch, replacer)
    write = WriteContext(
        ORG, NS, "kb/new.md", "knowledge.upsert", "human:ada", None, _doc("kb/new.md")
    )
    # what the write's `replaces` names, and the replaces edges stored before it
    worlds = {
        "nothing": ((), []),
        "alone": ((_replaced(),), []),
        "beside": ((_replaced(),), [_replaces_edge("r9", replacer, OLD)]),
    }
    runs: dict[str, SimpleNamespace] = {}
    for world, (names, edges) in worlds.items():
        store.edges = list(edges)
        store.marks = {OLD: [_code_mark()]}
        runs[world] = await _in_request(replace(write, links=LinkPlan(None, names)))
        assert (store.marks[OLD] == []) == bool(names)  # closed `replaced` when named
    assert runs["alone"].out == runs["beside"].out
    assert runs["alone"].left == runs["beside"].left
    # the ledger figures, which `Server-Timing` renders, and the notes, beside the empty
    # `replaces`: the edge insert is one statement of 1 ms that reads no row
    named, empty = runs["alone"].left, runs["nothing"].left
    own_edge = {"out_ch_statements": 1, "out_ch_elapsed_ms": 1}
    assert {k: float(v) - own_edge.get(k, 0) for k, v in named[1].items()} == {
        k: float(v) for k, v in empty[1].items()
    }
    assert named[2:] == empty[2:]


NEW = (NS, "kb/new.md")


@pytest.mark.asyncio
async def test_a_replaced_document_restored_records_its_changed_source_and_opens_no_mark(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rename's old address restored while the new address replaces it: the source that
    changed meanwhile is recorded revised, and no source mark opens."""
    store.edges = [_edge("e1", A), _replaces_edge("r1", NEW, PAGE)]

    async def heads(org: str, addresses: Any) -> dict[tuple[str, str], TargetHead]:
        return {(NS, A): TargetHead(4, "h4", "-", False)}

    monkeypatch.setattr(link_targets, "heads", heads)
    restored = replace(_item(None, prior=_doc(superseded_at=AT)), inert_edges="revive")
    wave = LinkWave(ORG, AT)
    await link_effects.plan_links(
        wave, [restored], store.marks, links_open=False, foreign=_foreign(store)
    )
    plan = wave.to_plan()
    assert [(r["edge_id"], r["state"], r["target_revision_now"]) for r in plan.links] == [
        ("e1", "revised", 4)
    ]
    assert plan.marks.transitions == [] and wave.outcomes[PAGE].marks_open == []


@pytest.mark.asyncio
async def test_an_older_revision_on_a_replaced_page_links_with_no_part(store: _Store) -> None:
    store.edges = [_replaces_edge("r1", NEW, PAGE)]
    head = TargetHead(4, "h4", "-", False)
    wave = LinkWave(ORG, AT)
    await link_effects.plan_links(
        wave,
        [_item(LinkPlan((_source(A, 3, head),)))],
        store.marks,
        links_open=False,
        foreign=_foreign(store),
    )
    plan = wave.to_plan()
    (row,) = plan.links
    assert (row["state"], row["target_revision"], row["target_revision_now"]) == ("revised", 3, 4)
    assert plan.marks.transitions == [] and wave.outcomes[PAGE].marks_open == []
    assert store.reads == ["edges", "naming replaces"]


@pytest.mark.asyncio
async def test_a_deleted_document_ends_its_replaces_links(store: _Store) -> None:
    store.edges = [_replaces_edge("r1", PAGE, OLD)]
    wave = LinkWave(ORG, AT)
    gone = LinkItem(key=PAGE, prior=_doc(), row=None, links=None, actor="human:ada", channel="cli")
    await link_effects.plan_links(
        wave, [gone], store.marks, links_open=False, foreign=_foreign(store)
    )
    (row,) = wave.to_plan().links
    assert row["edge_id"] == "r1" and row["tombstoned_at"] is not None
    assert PAGE not in wave.outcomes and not wave.effects


DECISION = "decision:" + "a" * 16
DECISION_NS = "team-arch"


def _rests_on_edge(edge_id: str = "d1") -> LinkRow:
    return document_links.link_row(
        org=ORG,
        namespace=PAGE[0],
        source_uri=PAGE[1],
        kind="rests_on",
        edge_id=edge_id,
        user_id="ada",
        declared_by="frontmatter",
        target_namespace=DECISION_NS,
        target_uri=DECISION,
        target_key=rules.target_key(ORG, DECISION_NS, DECISION),
        target_user_id="-",
        target_revision=3,
        target_sha256="c" * 64,
        state="revised",
        target_revision_now=4,
    )


def _decision_mark(*keys: str) -> Mark:
    """An open decision mark with one part per decision of DECISION_NS (DECISION alone)."""
    changes = [
        marks.PartChange(
            key=f"{DECISION_NS}/{k}",
            kind="decision",
            channel="frontmatter",
            declared="",
            state="revised",
            change_kind="revised",
            commit="",
            author="",
            place=None,
            was=None,
            revision_used=3,
            revision_now=4,
        )
        for k in keys or (DECISION,)
    ]
    out = marks.raise_parts(
        None,
        changes,
        namespace=PAGE[0],
        source_uri=PAGE[1],
        cause="decision",
        section_key=DOCUMENT_KEY,
        section_path=(),
        section_sha256="",
        at=AT,
        mark_id="m-decision",
    )
    assert out is not None
    return out


def _key_state(key: str) -> KeyState:
    """A live decided key at ordinal 2, last written by no user."""
    return KeyState(
        key=key,
        exists=True,
        live=True,
        stage="decided",
        ordinal=2,
        claims="1" * 32,
        outcome="2" * 32,
        success=None,
        team_live=True,
        last_user_id="-",
        departure=None,
        changed_at=AT,
        successor_key="",
        lagging=False,
        fingerprint="f" * 16,
    )


def _rests_on_rows(plan: WavePlan) -> list[LinkRow]:
    return [r for r in plan.links if r["kind"] == "rests_on"]


@pytest.mark.asyncio
async def test_a_later_builds_rests_on_edges_survive_revisions_end_on_delete_and_move_with_identity(
    store: _Store,
) -> None:
    """Fails when a build that writes no rests_on edge drops one a later build linked on
    a revision, leaves it live after a delete, or keeps the old identity on a move (a user
    erasure would then miss it)."""
    store.edges = [_replaces_edge("r1", PAGE, OLD), _rests_on_edge()]
    revised = replace(_item(None), older_record=True)
    wave = LinkWave(ORG, AT)
    await link_effects.plan_links(
        wave, [revised], store.marks, links_open=False, foreign=_foreign(store)
    )
    assert _rests_on_rows(wave.to_plan()) == []

    gone = LinkItem(key=PAGE, prior=_doc(), row=None, links=None, actor="human:ada", channel="cli")
    wave = LinkWave(ORG, AT)
    await link_effects.plan_links(
        wave, [gone], store.marks, links_open=False, foreign=_foreign(store)
    )
    ended = {r["edge_id"]: r["tombstoned_at"] for r in wave.to_plan().links}
    assert ended == {"r1": AT, "d1": AT}

    moved = replace(_item(None), row=_doc(revision=3, sha="p3", user_id="-", agent="bot"))
    wave = LinkWave(ORG, AT)
    await link_effects.plan_links(
        wave, [moved], store.marks, links_open=False, foreign=_foreign(store)
    )
    (row,) = _rests_on_rows(wave.to_plan())
    assert (row["edge_id"], row["user_id"], row["agent"]) == ("d1", "-", "bot")
    assert (row["tombstoned_at"], row["state"], row["target_revision"]) == (None, "revised", 3)


@pytest.mark.asyncio
async def test_a_moved_document_carries_its_rests_on_edges(store: _Store) -> None:
    """Fails when knowledge.move leaves a later build's rests_on edge behind: the source's
    delete ends it, and the moved document keeps its decision mark with no live edge."""
    dst = _doc("kb/moved.md", namespace="team", user_id="-", agent="bot")
    left = document_links.link_row(_rests_on_edge("d0"), namespace="team", source_uri="kb/moved.md")
    store.edges = [_edge("e1", A), _rests_on_edge(), _replaces_edge("r1", PAGE, OLD), left]
    rows, ids = await link_effects.carry_on_move(
        _doc(), dst, actor="human:ada", at=AT, rests_on=True
    )
    assert sorted(ids) == ["d1", "e1"]  # the arrival's frontmatter plans its replaces again
    (copy,) = [r for r in rows if r["edge_id"] == ids["d1"]]
    assert (copy["namespace"], copy["source_uri"], copy["kind"]) == (
        "team",
        "kb/moved.md",
        "rests_on",
    )
    assert (copy["user_id"], copy["agent"], copy["tombstoned_at"]) == ("-", "bot", None)
    kept = ("target_namespace", "target_uri", "target_key", "target_revision", "state")
    assert {k: copy[k] for k in kept} == {k: store.edge("d1")[k] for k in kept}  # type: ignore[literal-required]
    (ended,) = [r for r in rows if r["edge_id"] == "d0"]  # a deleted document's, left there
    assert ended["tombstoned_at"] == AT


@pytest.mark.asyncio
@pytest.mark.parametrize("links_open", [True, False])
async def test_a_revision_naming_no_decision_ends_rests_on_edges_and_closes_parts(
    store: _Store, links_open: bool
) -> None:
    """Fails when a revision whose text names no decision, after a record that named
    them, leaves its edges live or its part open, also while the gate is closed (its
    record then reads as current once the gate opens, and nothing would end them)."""
    replaces = _replaces_edge("r1", PAGE, OLD)
    store.edges = [replaces, _rests_on_edge()]
    store.marks[PAGE] = [_decision_mark()]
    wave = LinkWave(ORG, AT)
    item = replace(_item(None), fm_decisions=(), previous_decisions=True)
    assert not item.quick
    assert replace(item, previous_decisions=False).quick
    await link_effects.plan_links(
        wave, [item], store.marks, links_open=links_open, foreign=_foreign(store)
    )
    plan = wave.to_plan()
    assert [(r["edge_id"], r["tombstoned_at"]) for r in plan.links] == [("d1", AT)]
    (t,) = plan.marks.transitions
    assert t.before is not None and t.before.cause == "decision"
    assert t.after.closed_at is not None
    assert [p["how"] for p in t.after.parts] == ["decision_dropped"]
    assert [r.mark_id for r in wave.outcomes[PAGE].marks_cleared] == ["m-decision"]


@pytest.mark.asyncio
@pytest.mark.parametrize("links_open", [False, True])
async def test_a_linkable_decision_links_only_once_the_gate_opens(
    store: _Store, monkeypatch: pytest.MonkeyPatch, links_open: bool
) -> None:
    """Fails when a write links a decision while a replica that cannot read the rests_on
    kind may still serve: no rests_on row is built until the gate opens, and then one."""

    async def resolve_refs(org: str, refs: Any, **_: Any) -> dict[Any, Resolution]:
        return {r: Resolution("linkable", _key_state(r[1])) for r in refs}

    built: list[str] = []
    real = document_links.link_row

    def link_row(*args: Any, **fields: Any) -> LinkRow:
        row = real(*args, **fields)
        built.append(row["kind"])
        return row

    monkeypatch.setattr(decision_targets, "resolve_refs", resolve_refs)
    monkeypatch.setattr(document_links, "link_row", link_row)
    wave = LinkWave(ORG, AT)
    item = replace(_item(None), fm_decisions=(DECISION,))
    await link_effects.plan_links(
        wave, [item], store.marks, links_open=links_open, foreign=_foreign(store)
    )
    rows = _rests_on_rows(wave.to_plan())
    warnings = [(w.key, w.code) for w in wave.outcomes[PAGE].link_warnings]
    if links_open:
        assert built == ["rests_on"]
        (row,) = rows
        assert (row["target_namespace"], row["target_uri"]) == (PAGE[0], DECISION)
        assert (row["target_revision"], row["target_revision_now"], row["state"]) == (2, 2, "live")
        assert warnings == []
    else:
        assert built == [] and rows == []
        assert warnings == [("decisions", "not_linked_yet")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("inert", "user", "ends"),
    [("end", "ada", True), ("end", "bob", True), ("revive", "ada", False), ("ended", "ada", False)],
)
async def test_a_new_document_over_a_deleted_one_ends_the_rests_on_edges_left_live(
    store: _Store, inert: link_effects.InertEdges, user: str, ends: bool
) -> None:
    """Fails when a new document over a deleted one, whose delete's effects did not land,
    keeps that document's rests_on edges (it would rest on decisions its text never
    named, under its identity) or leaves its decision mark's parts open; under another
    identity, when the identity move writes the ended edge again live. A restore revives
    the edges the delete ended, and a move ended them when it carried its own."""
    store.edges = [_rests_on_edge()]
    store.marks[PAGE] = [_decision_mark()]
    item = replace(
        _item(None, prior=_doc(superseded_at=AT)),
        row=_doc(revision=3, sha="p3", user_id=user),
        inert_edges=inert,
    )
    assert item.quick == (inert == "ended")  # the move's arrival plans nothing
    wave = LinkWave(ORG, AT)
    await link_effects.plan_links(
        wave, [item], store.marks, links_open=False, foreign=_foreign(store)
    )
    plan = wave.to_plan()
    assert [(r["edge_id"], r["tombstoned_at"], r["user_id"]) for r in plan.links] == (
        [("d1", AT, user)] if ends else []
    )
    assert [p["how"] for t in plan.marks.transitions for p in t.after.parts] == (
        ["decision_dropped"] if ends else []
    )


def test_decision_closes_apply_by_precedence() -> None:
    """Fails when several hows close a decision mark in another order than CLOSE_ORDER: a
    part named under two keeps the lower one, or the mark records a return that an
    erased decision outranks."""
    d1, d2, d3 = (f"decision:{c * 16}" for c in "abc")
    wave = LinkWave(ORG, AT)
    wave.decision_marks[PAGE] = _decision_mark(d1, d2, d3)
    close = marks.Close(how="confirmed", by="human:ada", by_kind="person", channel="cli", at=AT)
    a1, a2, a3 = (f"{DECISION_NS}/{d}" for d in (d1, d2, d3))
    closes: dict[marks.CloseHow, set[str]] = {
        "decision_dropped": {a1},
        "decision_gone": {a1, a3},
        "decision_returned": {a2},
    }
    wave.close_decisions(PAGE, closes, close)
    m = wave.decision_marks[PAGE]
    assert {p["key"]: p["how"] for p in m.parts} == {
        a1: "decision_gone",
        a2: "decision_returned",
        a3: "decision_gone",
    }
    assert (m.open, m.closed_how, wave.actors[PAGE]) == (False, "decision_gone", "human:ada")


@pytest.mark.asyncio
async def test_a_revision_keeping_the_key_leaves_rests_on_edges(store: _Store) -> None:
    store.edges = [_rests_on_edge()]
    store.marks[PAGE] = [_decision_mark()]
    wave = LinkWave(ORG, AT)
    item = replace(_item(None), older_record=True)
    await link_effects.plan_links(
        wave, [item], store.marks, links_open=False, foreign=_foreign(store)
    )
    plan = wave.to_plan()
    assert plan.links == [] and plan.marks.transitions == []
    assert [r.mark_id for r in wave.outcomes[PAGE].marks_open] == ["m-decision"]


@pytest.mark.asyncio
async def test_a_write_over_an_older_builds_record_ends_the_frontmatter_link_its_text_dropped(
    store: _Store,
) -> None:
    """An older build's edit dropped the `replaces` key and recorded no link: the next
    write's parse names none either, so only the older record says to read the edges."""
    store.edges = [_replaces_edge("r1", PAGE, OLD)]
    dropped = replace(_item(None), fm_links=(), previous_fm_links=())
    wave = LinkWave(ORG, AT)
    await link_effects.plan_links(
        wave, [dropped], store.marks, links_open=False, foreign=_foreign(store)
    )
    assert store.reads == [] and wave.to_plan().links == []
    await link_effects.plan_links(
        wave,
        [replace(dropped, older_record=True)],
        store.marks,
        links_open=False,
        foreign=_foreign(store),
    )
    (row,) = wave.to_plan().links
    assert row["edge_id"] == "r1" and row["tombstoned_at"] is not None


class _BulkRoute:
    """A bulk route's effects under its own hold of every entry: anchoring plans nothing,
    each write wave's edges land in the store, and the effect waves' plans are kept."""

    def __init__(self, store: _Store, monkeypatch: pytest.MonkeyPatch) -> None:
        self.claims = FakeLeases.install(monkeypatch, heads=False)
        self.waves: list[WavePlan] = []  # the route's write waves
        self.effects: list[WavePlan] = []  # the effect waves

        async def plan_revision(row: DocumentRow, **_: Any) -> RevisionPlan:
            return RevisionPlan(NS, row.source_uri, anchors=[], parse=None, outcome=AnchorOutcome())

        async def write_plans(plans: Any, *, links: WavePlan) -> None:
            self.waves.append(links)
            store.edges += links.links

        async def write_wave(plan: WavePlan) -> None:
            self.effects.append(plan)

        monkeypatch.setattr(anchoring, "plan_revision", plan_revision)
        monkeypatch.setattr(anchoring, "write_plans", write_plans)
        monkeypatch.setattr(mark_writes, "write_wave", write_wave)

    async def write(self, ctxs: list[WriteContext]) -> None:
        keys = [(c.namespace, c.source_uri) for c in ctxs]
        async with source_claims.claim_keys(ORG, keys) as held:
            assert held
            await document_effects.after_publish_many(ctxs)

    def closed(self) -> dict[tuple[str, str], set[tuple[str, str]]]:
        """Each document an effect wave closed a mark of, with its parts' (how, edge)."""
        return {
            (t.after.namespace, t.after.source_uri): {
                (p["how"], p["replaced_edge"]) for p in t.after.parts
            }
            for plan in self.effects
            for t in plan.marks.transitions
            if t.after.closed_at is not None
        }


def _written(uri: str, links: LinkPlan | None = None) -> WriteContext:
    return WriteContext(
        ORG, NS, uri, "knowledge.bulk_add", "human:ada", None, _doc(uri), None, links
    )


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the route's effects run
async def test_a_bulk_wave_holding_a_replacer_and_the_document_it_replaces_closes_its_marks(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.marks[OLD] = [_code_mark()]
    route = _BulkRoute(store, monkeypatch)
    await route.write([_written(OLD[1]), _written(PAGE[1], LinkPlan(None, (_replaced(),)))])
    ((edge,),) = [w.links for w in route.waves]
    assert len(route.claims.takes) == 1  # the route's own: the held document is not taken
    assert route.closed() == {OLD: {("replaced", edge["edge_id"])}}


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the route's effects run
async def test_a_bulk_of_150_closes_the_marks_of_a_document_its_second_wave_replaces(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    uris = [f"kb/e{i:03}.md" for i in range(150)]
    replaced = (NS, uris[10])
    store.marks[replaced] = [_code_mark(replaced)]
    route = _BulkRoute(store, monkeypatch)
    ctxs = [_written(u) for u in uris]
    ctxs[130] = _written(uris[130], LinkPlan(None, (_replaced(uris[10]),)))
    await route.write(ctxs)
    first, second = route.waves
    (edge,) = second.links
    assert first.links == [] and edge["source_uri"] == uris[130]
    assert len(route.claims.takes) == 1
    assert route.closed() == {replaced: {("replaced", edge["edge_id"])}}


HIDDEN = (naming.shadow_of(NS), "kb/hidden.md")  # another label's document's address
# The request reads the target and no label set of its shadow, whose sets its loader read.
_UNSERVED = label_scope.LabelScope(targets=(NS,), shadows={}, loaded={HIDDEN[0]: frozenset({7})})


def _anchoring_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """A text write's anchoring reads: no anchor rules or repository, and every source
    readable."""
    from server.knowledge.app.document_rules import NamespaceAnchorRules

    async def rules(org: str, ns: str) -> NamespaceAnchorRules:
        return NamespaceAnchorRules()

    async def targets(org: str, repo_ids: Any) -> dict[str, Any]:
        return {}

    async def readable(org: str, found: Any) -> set[tuple[str, str]]:
        return set(found)

    monkeypatch.setattr(anchoring, "anchor_rules_of", rules)
    monkeypatch.setattr(anchoring, "anchor_targets", targets)
    monkeypatch.setattr(anchoring, "trunk_namespace_of", lambda org, ns: "")
    monkeypatch.setattr(link_targets, "readable", readable)


def _publication_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    """The removal of a head under the Postgres authority whose tombstone commits and is
    still to publish (`PublicationPending`): no hold, and none of the delete's effects
    run, as the worker runs them once it publishes the tombstone."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from server.core.pg_lease import PublicationPending
    from server.knowledge.store import datasets as datasets_repo
    from server.knowledge.store import documents as documents_repo

    async def held_set(org: str, namespace: str) -> Any:
        return SimpleNamespace(covers=lambda names, uri: False)

    @asynccontextmanager
    async def removal(path: str, **_: Any) -> Any:
        yield []

    async def forget_published(org: str, namespace: str, versions: Any) -> None:
        return None

    committed = documents_repo.insert_one

    async def insert_one(row: Any, **kw: Any) -> None:
        await committed(row, **kw)
        if row["superseded_at"] is not None:
            raise PublicationPending()

    monkeypatch.setattr(writes.legal_holds, "held_set", held_set)
    monkeypatch.setattr(writes.governance_journal, "removal", removal)
    monkeypatch.setattr(datasets_repo, "forget_published", forget_published)
    monkeypatch.setattr(documents_repo, "insert_one", insert_one)


@contextmanager
def _one_request() -> Iterator[None]:
    """An HTTP request of its own (`request_work.http_owner`), as the transport runs every
    op: inside one, a write's work over a document its caller is not served runs as private
    work apart from the request (`labels.unserved_apart`); outside one it runs as
    written."""
    with request_work.http_owner({}), request_work.bind(request_work.RequestWork()):
        yield


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize("postgres", [False, True])
@pytest.mark.parametrize("removed", [True, False])
async def test_a_write_over_a_document_its_writer_is_not_served_inherits_none_of_its_links(
    store: _Store, monkeypatch: pytest.MonkeyPatch, postgres: bool, removed: bool
) -> None:
    """Fails when a write over another label's document at its address, which it writes
    over as none, leaves that document's edges live or its marks open under the new
    document: every reader of the new document would be served the hidden document's
    sources (`knowledge.get`, outline, search, `knowledge.inspect`), the writer's answer
    would name its open source mark, and a change of one of its sources would open a
    source mark on the new document. The hidden document is live and the write removes
    it, its delete's effects not landed (deferred, or under Postgres a tombstone that
    committed and is still to publish, which the removal takes as done), or it was
    deleted before, its derived_from edges left live and inert for a restore. Its state
    ends under the write's claim before the row lands, as private work and under its own
    identity, and the write answers as a first write of an address."""
    from tests.unit.document_store_fake import DocumentWrites

    _anchoring_reads(monkeypatch)
    docs = DocumentWrites(monkeypatch, postgres=postgres)
    who = {"namespace": HIDDEN[0], "label_set_id": 7, "user_id": "hid"}
    hidden = _doc(HIDDEN[1], superseded_at=AT, **who)
    if removed:
        hidden = hidden.model_copy(update={"superseded_at": None})
    docs.documents[HIDDEN[1]] = hidden
    edges = [_edge("h1", A, HIDDEN, user_id="hid"), _edge("h2", B, HIDDEN, user_id="hid")]
    if removed:  # what the removal's effects would have ended or closed
        rests_on = document_links.link_row(
            _rests_on_edge("h3"), namespace=HIDDEN[0], source_uri=HIDDEN[1], user_id="hid"
        )
        edges.append(rests_on)
        store.marks[HIDDEN] = [_source_mark(edges[0], page=HIDDEN)]
    store.edges = list(edges)

    if postgres:
        _publication_pending(monkeypatch)
    else:

        async def deferred(org: str, doc: DocumentRow, **_: Any) -> None:
            gone = {"version": doc.version + 1, "superseded_at": AT}
            docs.documents[doc.source_uri] = doc.model_copy(update=gone)

        monkeypatch.setattr(writes, "_remove_unserved", deferred)
    inserted: list[tuple[str, str, bool, bool]] = []  # (table, document row in, private, op)
    landed = store._landed

    def recorded(table: str, rows: Any) -> None:
        if rows:
            row_in = docs.documents[HIDDEN[1]].label_set_id == 0
            private, op = codes_only(), ch._op_named_var.get()
            inserted.append((table, "after" if row_in else "before", private, op))
        landed(table, rows)

    monkeypatch.setattr(store, "_landed", recorded)
    unserved = _UNSERVED

    def body(uri: str) -> KnowledgeUpsertInput:
        return KnowledgeUpsertInput(
            org=ORG, namespace=HIDDEN[0], source_uri=uri, title="Mine", content="# Mine\n"
        )

    with _one_request():
        out = await writes.handle_knowledge_upsert(body(HIDDEN[1]), scope=unserved)
    live = [
        e["edge_id"]
        for e in store.edges
        if (e["namespace"], e["source_uri"]) == HIDDEN and e["tombstoned_at"] is None
    ]
    source = LinkItem((NS, A), _doc(A, sha="h3"), _doc(A, revision=4, sha="h4"), None, "x", "cli")
    observed = await link_effects.source_changes(ORG, [source])
    assert (live, store.source_parts(HIDDEN), observed) == ([], [], {})
    ended = [e for e in store.edges if e["edge_id"] in {"h1", "h2", "h3"}]
    assert {(e["edge_id"], e["user_id"]) for e in ended} == {(e["edge_id"], "hid") for e in edges}
    # Ended before the row, as private work under the write's op; the write's own wave
    # after it, at a shadow address run apart from the request too (`document_effects._wave`).
    before = {(t, private, op) for t, when, private, op in inserted if when == "before"}
    assert (document_links.TABLE, True, True) in before
    assert {private for _, when, private, _ in inserted if when == "before"} == {True}
    assert {private for _, when, private, _ in inserted if when == "after"} == {True}
    with _one_request():
        first = await writes.handle_knowledge_upsert(body("kb/first.md"), scope=unserved)
    differ = {"doc_id", "source_uri", "revision"}
    assert out.model_dump(exclude=differ) == first.model_dump(exclude=differ)


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize("postgres", [False, True])
@pytest.mark.parametrize("removed", [True, False])
async def test_a_bulk_entry_over_a_document_its_writer_is_not_served_inherits_none_of_its_links(
    store: _Store, monkeypatch: pytest.MonkeyPatch, postgres: bool, removed: bool
) -> None:
    """The batch's case of the single write's above: a `knowledge.bulk_add` entry over a
    document of the target under a removal entry its writer does not hold, which it
    writes over as none. Fails when that document's edges stay live or its marks open
    under the new document. The hidden document is live and the batch removes it, its
    delete's effects not landed (deferred, or under Postgres a tombstone that committed
    and is still to publish), or it was deleted before, its derived_from edges left live
    and inert for a restore. Its state ends under the batch's claims before the rows
    land, as private work and under its own identity, and the entry answers as the
    batch's entry at an empty address does."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from server.core.pg_lease import PublicationPending
    from server.knowledge.api.models_knowledge import KnowledgeBulkAddInput
    from tests.unit.document_store_fake import DocumentWrites

    _anchoring_reads(monkeypatch)
    docs = DocumentWrites(monkeypatch, postgres=postgres)
    removal = "fin#0:default_label"  # a removal entry of the target the writer does not hold
    page = (NS, "kb/hidden.md")
    hidden = _doc(page[1], superseded_at=AT, user_id="hid", reach_removed=[removal])
    if removed:
        hidden = hidden.model_copy(update={"superseded_at": None})
    docs.documents[page[1]] = hidden
    edges = [_edge("h1", A, page, user_id="hid"), _edge("h2", B, page, user_id="hid")]
    if removed:  # what the removal's effects would have ended or closed
        rests_on = document_links.link_row(
            _rests_on_edge("h3"), namespace=NS, source_uri=page[1], user_id="hid"
        )
        edges.append(rests_on)
        store.marks[page] = [_source_mark(edges[0], page=page)]
    store.edges = list(edges)

    async def loader(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, unheld={NS: (removal,)})

    async def held_set(org: str, namespace: str) -> Any:
        return SimpleNamespace(covers=lambda names, uri: False)

    @asynccontextmanager
    async def journal_removal(path: str, **_: Any) -> Any:
        yield []

    async def effects_not_landed(
        org: str, namespace: str, uris: list[str], latest: list[DocumentRow], **_: Any
    ) -> dict[str, int]:
        for doc in latest:
            gone = {"version": doc.version + 1, "superseded_at": AT}
            docs.documents[doc.source_uri] = doc.model_copy(update=gone)
        if postgres:  # committed, its effects run once it publishes
            raise PublicationPending()
        return {}  # deferred

    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    monkeypatch.setattr(governance_journal, "removal", journal_removal)
    monkeypatch.setattr(writes, "_delete_stored", effects_not_landed)
    inserted: list[tuple[str, str, bool, bool]] = []  # (table, document row in, private, op)
    landed = store._landed

    def recorded(table: str, rows: Any) -> None:
        if rows:
            row_in = not docs.documents[page[1]].reach_removed
            private, op = codes_only(), ch._op_named_var.get()
            inserted.append((table, "after" if row_in else "before", private, op))
        landed(table, rows)

    monkeypatch.setattr(store, "_landed", recorded)
    entries = [
        {"source_uri": uri, "title": "Mine", "content": "# Mine\n"}
        for uri in (page[1], "kb/first.md")
    ]
    with _one_request():
        out = await writes.handle_knowledge_bulk_add(
            KnowledgeBulkAddInput.model_validate({"org": ORG, "namespace": NS, "entries": entries})
        )
    live = [
        e["edge_id"]
        for e in store.edges
        if (e["namespace"], e["source_uri"]) == page and e["tombstoned_at"] is None
    ]
    source = LinkItem((NS, A), _doc(A, sha="h3"), _doc(A, revision=4, sha="h4"), None, "x", "cli")
    observed = await link_effects.source_changes(ORG, [source])
    assert (live, store.source_parts(page), observed) == ([], [], {})
    ended = [e for e in store.edges if e["edge_id"] in {"h1", "h2", "h3"}]
    assert {(e["edge_id"], e["user_id"]) for e in ended} == {(e["edge_id"], "hid") for e in edges}
    # Ended before the rows, as private work under the write's op; the write's own after.
    before = {(t, private, op) for t, when, private, op in inserted if when == "before"}
    assert (document_links.TABLE, True, True) in before
    assert {private for _, when, private, _ in inserted if when == "before"} == {True}
    assert {private for _, when, private, _ in inserted if when == "after"} == {False}
    over_hidden, first = out.outcomes or []
    differ = {"source_uri", "revision"}
    assert over_hidden.model_dump(exclude=differ) == first.model_dump(exclude=differ)
    assert docs.documents[page[1]].content == "# Mine\n"


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
async def test_a_batch_ends_what_every_hidden_document_left_in_one_wave(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch writes over two documents of the target under a removal entry its writer
    does not hold: a live one, which it removes with its delete's effects deferred, and
    one deleted before. Fails when an edge of either stays live, or when their ends take
    more than one insert of edges before the rows land: one wave ends what every such
    document left, whatever their number."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from server.knowledge.api.models_knowledge import KnowledgeBulkAddInput
    from tests.unit.document_store_fake import DocumentWrites

    _anchoring_reads(monkeypatch)
    docs = DocumentWrites(monkeypatch)
    removal = "fin#0:default_label"  # a removal entry of the target the writer does not hold
    pages = [(NS, "kb/live.md"), (NS, "kb/deleted.md")]
    for (_, uri), gone in zip(pages, [None, AT], strict=True):
        docs.documents[uri] = _doc(uri, superseded_at=gone, user_id="hid", reach_removed=[removal])
    store.edges = [_edge("h1", A, pages[0], user_id="hid"), _edge("h2", B, pages[1], user_id="hid")]

    async def loader(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, unheld={NS: (removal,)})

    async def held_set(org: str, namespace: str) -> Any:
        return SimpleNamespace(covers=lambda names, uri: False)

    @asynccontextmanager
    async def journal_removal(path: str, **_: Any) -> Any:
        yield []

    async def effects_deferred(
        org: str, namespace: str, uris: list[str], latest: list[DocumentRow], **_: Any
    ) -> dict[str, int]:
        for doc in latest:
            gone = {"version": doc.version + 1, "superseded_at": AT}
            docs.documents[doc.source_uri] = doc.model_copy(update=gone)
        return {}

    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    monkeypatch.setattr(governance_journal, "removal", journal_removal)
    monkeypatch.setattr(writes, "_delete_stored", effects_deferred)
    before_rows: list[str] = []  # each table inserted into before the rows land
    landed = store._landed

    def recorded(table: str, rows: Any) -> None:
        if rows and all(docs.documents[uri].reach_removed for _, uri in pages):
            before_rows.append(table)
        landed(table, rows)

    monkeypatch.setattr(store, "_landed", recorded)
    entries = [{"source_uri": uri, "title": "Mine", "content": "# Mine\n"} for _, uri in pages]
    with _one_request():
        out = await writes.handle_knowledge_bulk_add(
            KnowledgeBulkAddInput.model_validate({"org": ORG, "namespace": NS, "entries": entries})
        )
    assert [(o.outcome, o.revision) for o in out.outcomes or []] == [("published", 3)] * 2
    assert [e["edge_id"] for e in store.edges if e["tombstoned_at"] is None] == []
    assert {(e["edge_id"], e["user_id"]) for e in store.edges} == {("h1", "hid"), ("h2", "hid")}
    assert before_rows.count(document_links.TABLE) == 1


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize("cut", ["edges", "after-edges"])
async def test_a_write_that_cannot_end_what_a_hidden_document_left_stores_nothing(
    store: _Store, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    """Fails when a write over a deleted document its writer is not served stores its row
    once ending that document's edges failed: the new document would take them; or when
    the end failed after its edge versions landed and leaves them ended: a restore of
    that document would come back with no sources, though nothing was written over it.
    The write raises, as one whose sent links did not land does, and the address keeps
    the deleted document with its edges live, for a retry to end."""
    from tests.unit.document_store_fake import DocumentWrites

    _anchoring_reads(monkeypatch)
    docs = DocumentWrites(monkeypatch)
    hidden = _doc(HIDDEN[1], namespace=HIDDEN[0], label_set_id=7, superseded_at=AT)
    docs.documents[HIDDEN[1]] = hidden
    store.edges = [_edge("h1", A, HIDDEN)]

    async def cut_off(rows: Any, **_: Any) -> None:
        raise RuntimeError("the insert was cut off")

    if cut == "edges":
        monkeypatch.setattr(document_links, "insert", cut_off)
    else:  # the parse records go in the wave's last step, once the edges are in
        monkeypatch.setattr(document_parses, "insert", cut_off)
    body = KnowledgeUpsertInput(
        org=ORG, namespace=HIDDEN[0], source_uri=HIDDEN[1], title="Mine", content="# Mine\n"
    )
    with _one_request(), pytest.raises(RuntimeError, match="cut off"):
        await writes.handle_knowledge_upsert(body, scope=_UNSERVED)
    assert (docs.documents[HIDDEN[1]], docs.chunks) == (hidden, [])
    assert [e["edge_id"] for e in store.edges if e["tombstoned_at"] is None] == ["h1"]


def _deleted_hidden(docs: Any, store: _Store) -> DocumentRow:
    """Another label's document deleted at `HIDDEN`, its derived_from edge to `A` left
    live and inert for a restore, `A` at revision 4 since."""
    who = {"namespace": HIDDEN[0], "label_set_id": 7, "user_id": "hid"}
    hidden = _doc(HIDDEN[1], superseded_at=AT, **who)
    docs.documents[HIDDEN[1]] = hidden
    store.edges = [_edge("h1", A, HIDDEN, user_id="hid")]
    store.heads = {(NS, A): TargetHead(4, "h4", "-", False)}
    return hidden


def _mine(uri: str = HIDDEN[1]) -> KnowledgeUpsertInput:
    return KnowledgeUpsertInput(
        org=ORG, namespace=HIDDEN[0], source_uri=uri, title="Mine", content="# Mine\n"
    )


def _store_failure(how: str) -> BaseException:
    """What the document row's insert raises, by how it failed."""
    from server.core.pg import PostgresUnavailableError
    from server.core.pg_lease import PublicationPending
    from server.knowledge.store.documents import OlderNotRetired
    from server.knowledge.store.pg_documents import HeadMoved

    return {
        "not-sent": RuntimeError("the insert was refused before it was sent"),
        "refused-postgres": PostgresUnavailableError("the commit was refused"),
        "sent": RuntimeError("the insert's answer was lost"),
        "sent-absent": RuntimeError("the insert's answer was lost"),
        "sent-unread": RuntimeError("the insert's answer was lost"),
        "cancelled-absent": asyncio.CancelledError(),
        "commit-unanswered": PostgresUnavailableError(
            "the commit's answer was lost", outcome_unknown=True
        ),
        "head-moved": HeadMoved(HIDDEN[1]),
        "publication-pending": PublicationPending(),
        "older-not-retired": OlderNotRetired(RuntimeError("the retirement was cut off")),
    }[how]


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize(
    ("how", "postgres", "back"),
    [
        ("not-sent", False, True),
        ("refused-postgres", True, True),
        ("sent", False, False),
        ("sent-absent", False, True),
        ("sent-unread", False, False),
        ("cancelled-absent", False, True),
        ("commit-unanswered", True, False),
        ("head-moved", True, False),
        ("publication-pending", True, False),
        ("older-not-retired", False, False),
    ],
)
async def test_a_write_whose_row_does_not_land_gives_back_the_sources_a_hidden_document_left(
    store: _Store, monkeypatch: pytest.MonkeyPatch, how: str, postgres: bool, back: bool
) -> None:
    """Fails when a write over a deleted document its writer is not served ends that
    document's derived_from edges and then stores nothing, and leaves them ended: a
    restore of that document would come back with no sources, though nothing was written
    over it. They come back live under their own identity, a version above the end's, as
    private work, and a restore observes them; so they do after an insert sent under the
    ClickHouse authority and answered by a failure, or cut by a cancel the store marks in
    flight, whose row the read that settles it finds absent. Fails too when they come
    back after a store that may have landed or did: such an insert whose row that read
    finds, or that the read failed for, a commit whose answer was lost, a row in that is
    still to publish or whose older chunks were not retired; or after a moved head, whose
    version holds the address: the new document would take them."""
    from server.knowledge.store import documents as documents_repo
    from tests.unit.ch_fake import write_attempt
    from tests.unit.document_store_fake import DocumentWrites

    _anchoring_reads(monkeypatch)
    docs = DocumentWrites(monkeypatch, postgres=postgres)
    hidden = _deleted_hidden(docs, store)
    failure = _store_failure(how)

    sent: dict[str, Any] = {}

    async def fails(row: Any, **_: Any) -> None:
        if how.startswith(("sent", "cancelled")):
            sent.update(row)
            with write_attempt():
                if isinstance(failure, asyncio.CancelledError):  # as `insert_many` marks it
                    pg.mark_commit_in_flight(failure)
                raise failure
        raise failure

    async def settled(org: str, namespace: str, uris: list[str], **_: Any) -> dict[str, int]:
        """The read that settles a sent insert: it finds the row, finds none, or fails."""
        if how == "sent-unread":
            raise RuntimeError("the read was cut off")
        return {sent["source_uri"]: int(sent["version"])} if how == "sent" else {}

    monkeypatch.setattr(documents_repo, "insert_one", fails)
    monkeypatch.setattr(documents_repo, "live_versions", settled)
    private: list[bool] = []
    landed_rows = store._landed

    def recorded(table: str, rows: Any) -> None:
        if rows and table == document_links.TABLE:
            private.append(codes_only())
        landed_rows(table, rows)

    monkeypatch.setattr(store, "_landed", recorded)
    with _one_request(), pytest.raises(type(failure)):
        await writes.handle_knowledge_upsert(_mine(), scope=_UNSERVED)
    assert docs.documents[HIDDEN[1]] == hidden
    live = [(e["edge_id"], e["user_id"]) for e in store.edges if e["tombstoned_at"] is None]
    restored = hidden.model_copy(update={"version": hidden.version + 1, "superseded_at": None})
    restore = LinkItem(HIDDEN, hidden, restored, None, "human:hid", "cli", inert_edges="revive")
    wave = LinkWave(ORG, AT)
    await link_effects.plan_links(
        wave, [restore], store.marks, links_open=False, foreign=_foreign(store)
    )
    observed = [(r["edge_id"], r["state"], r["target_revision_now"]) for r in wave.to_plan().links]
    expected = ([("h1", "hid")], [("h1", "revised", 4)]) if back else ([], [])
    assert (live, observed) == expected
    assert private == [True] * (2 if back else 1)  # the end, then the take-back


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize(
    ("how", "postgres", "back"),
    [
        ("not-sent", False, True),
        ("refused-postgres", True, True),
        ("sent", False, False),
        ("sent-absent", False, True),
        ("sent-unread", False, False),
        ("commit-unanswered", True, False),
        ("head-moved", True, False),
        ("head-moved-elsewhere", True, True),
        ("guarded-then-refused", True, False),
        ("publication-pending", True, False),
        ("older-not-retired", False, False),
    ],
)
async def test_a_batch_whose_rows_do_not_land_gives_back_the_sources_a_hidden_document_left(
    store: _Store, monkeypatch: pytest.MonkeyPatch, how: str, postgres: bool, back: bool
) -> None:
    """The batch's case of the single write's above: a `knowledge.bulk_add` entry over a
    deleted document of the target under a removal entry its writer does not hold, beside
    an entry at an empty address. Fails when the batch ends that document's derived_from
    edges, stores nothing and leaves them ended, or gives them back after rows that may
    have landed or did, or after a head moved at that address, whose version holds it,
    the entry guarded and left out of the commit sent again (`guarded-then-refused`) or
    not. A head moved at the other entry's address refuses the whole commit, this entry's
    row included, so its sources come back. Under the ClickHouse authority a commit sent
    and answered by a failure gives them back once the read that settles it finds none of
    its rows (`sent-absent`), and leaves them ended when that read finds them (`sent`) or
    fails (`sent-unread`)."""
    from server.knowledge.api.models_knowledge import KnowledgeBulkAddInput
    from server.knowledge.store import documents as documents_repo
    from server.knowledge.store.pg_documents import HeadMoved
    from tests.unit.ch_fake import write_attempt
    from tests.unit.document_store_fake import DocumentWrites

    _anchoring_reads(monkeypatch)
    docs = DocumentWrites(monkeypatch, postgres=postgres)
    removal = "fin#0:default_label"  # a removal entry of the target the writer does not hold
    page, first = (NS, HIDDEN[1]), "kb/first.md"
    hidden = _doc(page[1], superseded_at=AT, user_id="hid", reach_removed=[removal])
    docs.documents[page[1]] = hidden
    store.edges = [_edge("h1", A, page, user_id="hid")]
    store.heads = {(NS, A): TargetHead(4, "h4", "-", False)}
    failure = {
        "head-moved-elsewhere": HeadMoved(first),
        "guarded-then-refused": RuntimeError("the commit sent again was refused"),
    }.get(how) or _store_failure(how)
    commits: list[int] = []
    sent: dict[str, int] = {}

    async def loader(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, unheld={NS: (removal,)})

    async def held_set(org: str, namespace: str) -> Any:
        from types import SimpleNamespace

        return SimpleNamespace(covers=lambda names, uri: False)

    async def fails(rows: Any, **_: Any) -> None:
        commits.append(len(rows))
        if how == "guarded-then-refused" and len(commits) == 1:
            raise HeadMoved(page[1])  # the guarded entry is left out, the rest sent again
        if how.startswith("sent"):
            sent.update({r["source_uri"]: int(r["version"]) for r in rows})
            with write_attempt():
                raise failure
        raise failure

    async def settled(org: str, namespace: str, uris: list[str], **_: Any) -> dict[str, int]:
        """The read that settles a sent commit: it finds its rows, finds none, or fails."""
        if how == "sent-unread":
            raise RuntimeError("the read was cut off")
        return dict(sent) if how == "sent" else {}

    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(documents_repo, "live_versions", settled)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    monkeypatch.setattr(documents_repo, "insert_many", fails)
    private: list[bool] = []
    landed_rows = store._landed

    def recorded(table: str, rows: Any) -> None:
        if rows and table == document_links.TABLE:
            private.append(codes_only())
        landed_rows(table, rows)

    monkeypatch.setattr(store, "_landed", recorded)
    guarded = 0 if how == "guarded-then-refused" else None  # create-only, over none
    entries = [
        {
            "source_uri": page[1],
            "title": "Mine",
            "content": "# Mine\n",
            "expected_revision": guarded,
        },
        {"source_uri": first, "title": "Mine", "content": "# Mine\n"},
    ]
    with _one_request(), pytest.raises(type(failure)):
        await writes.handle_knowledge_bulk_add(
            KnowledgeBulkAddInput.model_validate({"org": ORG, "namespace": NS, "entries": entries})
        )
    assert docs.documents[page[1]] == hidden
    live = [(e["edge_id"], e["user_id"]) for e in store.edges if e["tombstoned_at"] is None]
    restored = hidden.model_copy(update={"version": hidden.version + 1, "superseded_at": None})
    restore = LinkItem(page, hidden, restored, None, "human:hid", "cli", inert_edges="revive")
    wave = LinkWave(ORG, AT)
    await link_effects.plan_links(
        wave, [restore], store.marks, links_open=False, foreign=_foreign(store)
    )
    observed = [(r["edge_id"], r["state"], r["target_revision_now"]) for r in wave.to_plan().links]
    expected = ([("h1", "hid")], [("h1", "revised", 4)]) if back else ([], [])
    assert (live, observed) == expected
    assert private == [True] * (2 if back else 1)  # the end, then the take-back
    assert commits == ([2, 1] if how == "guarded-then-refused" else [2])


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize("how", ["head-moved", "guarded-then-refused"])
async def test_a_batch_gives_back_the_sources_of_each_hidden_document_but_one_whose_head_moved(
    store: _Store, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Two entries of a batch are over deleted documents of the target under a removal
    entry their writer does not hold, whose state ends in one wave. A head moves at the
    first's address: the commit is refused (`head-moved`), or the first, guarded, is left
    out and the commit sent again is refused (`guarded-then-refused`). Fails when the
    first document's derived_from edges come back, another version holding its address,
    or the second's stay ended, no row having landed."""
    from server.knowledge.api.models_knowledge import KnowledgeBulkAddInput
    from server.knowledge.store import documents as documents_repo
    from server.knowledge.store.pg_documents import HeadMoved
    from tests.unit.document_store_fake import DocumentWrites

    _anchoring_reads(monkeypatch)
    docs = DocumentWrites(monkeypatch, postgres=True)
    removal = "fin#0:default_label"  # a removal entry of the target the writer does not hold
    moved, other = (NS, "kb/moved.md"), (NS, "kb/other.md")
    for _, uri in (moved, other):
        docs.documents[uri] = _doc(uri, superseded_at=AT, user_id="hid", reach_removed=[removal])
    store.edges = [_edge("h1", A, moved, user_id="hid"), _edge("h2", B, other, user_id="hid")]
    commits: list[int] = []

    async def loader(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, unheld={NS: (removal,)})

    async def held_set(org: str, namespace: str) -> Any:
        from types import SimpleNamespace

        return SimpleNamespace(covers=lambda names, uri: False)

    async def fails(rows: Any, **_: Any) -> None:
        commits.append(len(rows))
        if len(commits) == 1:
            raise HeadMoved(moved[1])
        raise RuntimeError("the commit sent again was refused")

    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    monkeypatch.setattr(documents_repo, "insert_many", fails)
    guarded = 0 if how == "guarded-then-refused" else None  # create-only, over none
    entries = [
        {
            "source_uri": moved[1],
            "title": "Mine",
            "content": "# Mine\n",
            "expected_revision": guarded,
        },
        {"source_uri": other[1], "title": "Mine", "content": "# Mine\n"},
    ]
    with _one_request(), pytest.raises(HeadMoved if how == "head-moved" else RuntimeError):
        await writes.handle_knowledge_bulk_add(
            KnowledgeBulkAddInput.model_validate({"org": ORG, "namespace": NS, "entries": entries})
        )
    live = [(e["edge_id"], e["user_id"]) for e in store.edges if e["tombstoned_at"] is None]
    assert (live, commits) == ([("h2", "hid")], [2] if how == "head-moved" else [2, 1])


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize("refusing", ["_replaced_now", "held_write"])
async def test_a_write_refused_after_it_removes_a_hidden_document_ends_none_of_its_sources(
    store: _Store, monkeypatch: pytest.MonkeyPatch, refusing: str
) -> None:
    """Fails when a write over another label's live document ends that document's
    derived_from edges as soon as it removes it, before the reads that can still refuse
    the write (the document it replaces, the held values): a refusal then stores nothing,
    and a restore of that document would come back with no sources. They end only just
    before the store."""
    from tests.unit.document_store_fake import DocumentWrites

    _anchoring_reads(monkeypatch)
    docs = DocumentWrites(monkeypatch)
    docs.documents[HIDDEN[1]] = _doc(HIDDEN[1], namespace=HIDDEN[0], label_set_id=7)
    store.edges = [_edge("h1", A, HIDDEN)]

    async def deferred(org: str, doc: DocumentRow, **_: Any) -> None:
        gone = {"version": doc.version + 1, "superseded_at": AT}
        docs.documents[doc.source_uri] = doc.model_copy(update=gone)

    async def refused(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("the read was cut off")

    monkeypatch.setattr(writes, "_remove_unserved", deferred)
    monkeypatch.setattr(writes.screening if refusing == "held_write" else writes, refusing, refused)
    with _one_request(), pytest.raises(RuntimeError, match="cut off"):
        await writes.handle_knowledge_upsert(_mine(), scope=_UNSERVED)
    assert docs.documents[HIDDEN[1]].superseded_at is not None and docs.chunks == []
    assert [e["edge_id"] for e in store.edges if e["tombstoned_at"] is None] == ["h1"]


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize("cut", ["store", "end"])
async def test_a_write_cancelled_again_and_again_holds_its_claim_until_the_sources_are_back(
    store: _Store, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    """Fails when a write over a deleted document its writer is not served, cancelled
    while it stores, or while the end of what that document left writes the rest of its
    wave once its edges are in (the end then takes them back itself), and cancelled again
    at each await after (an anyio cancel scope), stops waiting for the take-back of that
    document's derived_from edges: the source claim would be released while the
    take-back insert runs, and a retry that takes the claim and stores its row would then
    find the edges made live under it. The write unwinds only once the edges are back,
    holding the claim until then."""
    import anyio

    from tests.unit.document_store_fake import DocumentWrites

    _anchoring_reads(monkeypatch)
    docs = DocumentWrites(monkeypatch)
    _deleted_hidden(docs, store)
    storing, taking_back, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    held_after: list[frozenset[str]] = []  # the claims held once the take-back is in

    async def chunks_in(rows: Any, **_: Any) -> int:
        storing.set()
        await asyncio.Event().wait()  # cancelled here: the row is never sent
        return 0

    parses_in = document_parses.insert

    async def end_waits(rows: Any, **kw: Any) -> None:
        if not storing.is_set():  # the end's wave, its edges in: cancelled here
            storing.set()
            await asyncio.Event().wait()
        await parses_in(rows, **kw)

    links_in = document_links.insert

    async def take_back_waits(rows: Any, **kw: Any) -> None:
        if not all(r["tombstoned_at"] is None for r in rows):  # the end's
            return await links_in(rows, **kw)
        taking_back.set()
        await release.wait()
        await links_in(rows, **kw)
        held_after.append(frozenset(store.leases.held))
        return None

    if cut == "store":
        monkeypatch.setattr(writes.chunk_writes, "insert_chunks", chunks_in)
    else:
        monkeypatch.setattr(document_parses, "insert", end_waits)
    monkeypatch.setattr(document_links, "insert", take_back_waits)
    scopes: list[anyio.CancelScope] = []

    async def write() -> None:
        with _one_request(), anyio.CancelScope() as scope:
            scopes.append(scope)
            await writes.handle_knowledge_upsert(_mine(), scope=_UNSERVED)

    task = asyncio.create_task(write())
    await asyncio.wait_for(storing.wait(), 5)
    scopes[0].cancel()
    await asyncio.wait_for(taking_back.wait(), 5)
    for _ in range(50):  # the scope cancels the write again at each of its awaits
        await asyncio.sleep(0)
    unwound = task.done()
    release.set()
    await asyncio.wait_for(task, 5)
    assert (unwound, [bool(h) for h in held_after]) == (False, [True])
    assert [e["edge_id"] for e in store.edges if e["tombstoned_at"] is None] == ["h1"]


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
async def test_a_same_text_write_over_a_hidden_document_parses_its_own_record(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a write of the same title and text over another label's live document,
    which it removes with its delete's effects not landed, takes that document's live
    parse record as its own: the new document's sections, properties and anchor warnings
    would be the hidden document's record, stamped with its agent and version. The record
    is tombstoned before the row lands, and the write parses and records its own."""
    from tests.unit.document_store_fake import DocumentWrites

    _anchoring_reads(monkeypatch)
    docs = DocumentWrites(monkeypatch)
    parses: dict[str, Any] = {}  # source_uri -> its record, the highest version

    async def records(org: str, ns: str, uris: Any, **_: Any) -> dict[str, Any]:
        return {u: parses[u] for u in uris if u in parses}

    async def parses_in(rows: Any, **_: Any) -> None:
        store._landed(document_parses.TABLE, rows)
        for r in rows:
            held = parses.get(r["source_uri"])
            if held is None or held["version"] <= r["version"]:
                parses[r["source_uri"]] = r

    monkeypatch.setattr(document_parses, "records", records)
    monkeypatch.setattr(document_parses, "insert", parses_in)

    def body(agent: str) -> KnowledgeUpsertInput:
        return KnowledgeUpsertInput(
            org=ORG,
            namespace=HIDDEN[0],
            source_uri=HIDDEN[1],
            title="Same",
            content="# Same\n",
            agent=agent,
        )

    await writes.handle_knowledge_upsert(body("hid-agent"))
    hidden = docs.documents[HIDDEN[1]].model_copy(update={"label_set_id": 7})
    docs.documents[HIDDEN[1]] = hidden
    assert parses[HIDDEN[1]]["agent"] == "hid-agent"

    async def deferred(org: str, doc: DocumentRow, **_: Any) -> None:
        gone = {"version": doc.version + 1, "superseded_at": AT}
        docs.documents[doc.source_uri] = doc.model_copy(update=gone)

    monkeypatch.setattr(writes, "_remove_unserved", deferred)
    with _one_request():
        await writes.handle_knowledge_upsert(body("own-agent"), scope=_UNSERVED)
    mine, rec = docs.documents[HIDDEN[1]], parses[HIDDEN[1]]
    assert mine.content_sha256 == hidden.content_sha256 and mine.version > hidden.version + 1
    assert (rec["agent"], rec["doc_version"], rec["tombstoned_at"]) == (
        "own-agent",
        mine.version,
        None,
    )
