"""The write side of document links: every edge version and every source-mark version.

`plan_links` plans the edges and the source mark of the documents a write wave holds,
read again under their claims; the caller's one `write_plans` inserts them with the
wave's anchors and code marks. `write_effects` composes the effects on other documents
(the pages built from a source that changed, an edge whose reverse row is missing) and
writes them in claim waves of their own; what it cannot take now goes to the reconcile
as focus items. This module never inserts: every row lands through
`mark_writes.write_wave`, so two effects on one document compose into one version.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Literal

from server.core.ch import sequential_reads
from server.core.datetimes import naive_utc_now_ms
from server.knowledge.api.models_anchors import MarkRef
from server.knowledge.app import link_targets, mark_refs, mark_writes
from server.knowledge.app.link_targets import LinkPlan
from server.knowledge.app.mark_writes import WavePlan
from server.knowledge.domain import document_links as rules
from server.knowledge.domain import marks
from server.knowledge.domain.document_links import (
    EdgeFacts,
    EdgeWrite,
    LinkDiff,
    SentSource,
    TargetHead,
)
from server.knowledge.domain.marks import ClientChannel, Close, Mark, PartChange
from server.knowledge.domain.sections import DOCUMENT_KEY
from server.knowledge.store import document_links, document_marks
from server.knowledge.store.document_links import LinkRow
from server.knowledge.store.document_marks import DocIdentity
from server.knowledge.store.documents import DocumentRow

log = logging.getLogger("loom.knowledge.link_effects")

DocKey = tuple[str, str]  # (namespace, source_uri)
# The documents past this bound become reconcile focus items.
# not a setting: documents outside a route's wave its effects write inline, one claim wave
INLINE_DOCS_MAX = 100
EFFECT_WAVE_MAX = 100  # not a setting: documents one effects wave claims together
UNREADABLE = "source:unreadable"
UNAVAILABLE = "source:unavailable"
# What a write over a deleted document does to the derived_from edges its delete left
# live and inert: a restore observes them again ("revive"), a move ended them when it
# carried the moved page's own ("ended"), and any other write ends them ("end"): a new
# document names only the sources it sends.
InertEdges = Literal["end", "revive", "ended"]


@dataclass(frozen=True)
class LinkOutcome:
    """What a write answers of its source mark: the parts it closed and the mark open
    after it (parts named by edge id until `named`)."""

    marks_cleared: list[MarkRef] = field(default_factory=list)
    marks_open: list[MarkRef] = field(default_factory=list)
    changed: bool = False  # an edge or a source part changed


@dataclass(frozen=True)
class LinkItem:
    """One held document's write, as `plan_links` sees it."""

    key: DocKey
    prior: DocumentRow | None
    row: DocumentRow | None  # None for a delete
    links: LinkPlan | None  # the write's resolved derived_from; None: not sent
    actor: str
    channel: ClientChannel
    inert_edges: InertEdges = "end"

    @property
    def _over_deleted(self) -> bool:
        return (
            self.row is not None and self.prior is not None and self.prior.superseded_at is not None
        )

    @property
    def revived(self) -> bool:
        """A restore: the edges its delete left inert are observed again."""
        return self._over_deleted and self.inert_edges == "revive"

    def sent(self) -> list[SentSource] | None:
        """The sources the write names; None: its edges stay as they are. A write over a
        deleted document that sent none names none, so the edges the delete left end."""
        if self.links is not None:
            return [s.sent() for s in self.links.derived_from]
        return [] if self._over_deleted and self.inert_edges == "end" else None

    @property
    def identity_moved(self) -> bool:
        """The published row's identity tuple is not the prior's: its edges take it."""
        return (
            self.row is not None
            and self.prior is not None
            and _identity(self.prior) != _identity(self.row)
        )

    @property
    def quick(self) -> bool:
        """Nothing to plan, nothing to read: most writes."""
        return self.sent() is None and not self.revived and not self.identity_moved


@dataclass(frozen=True)
class ObserveEdges:
    """A source changed: observe these derived_from edges of the document again."""

    edge_ids: frozenset[str]
    heads: Mapping[str, TargetHead | None]  # edge id -> its source's new head; absent: read


@dataclass(frozen=True)
class ReindexEdges:
    """These live edges have no reverse row: a new version with no other change, which
    the view mirrors."""

    edge_ids: frozenset[str]


Effect = ObserveEdges | ReindexEdges


@dataclass(frozen=True)
class EffectsResult:
    left: int = 0  # documents past the inline limit, queued as reconcile focus items
    busy: int = 0  # documents another holder kept, queued the same way
    written: int = 0  # documents whose wave plan wrote a row
    raised: int = 0  # source parts raised or advanced


def _identity(row: DocumentRow) -> DocIdentity:
    return DocIdentity(row.agent, row.user_id, row.session_id)


def _new_edge_id() -> str:
    return str(uuid.uuid4())


def _source_mark(open_marks: Sequence[Mark]) -> Mark | None:
    """A document's source mark among its open marks."""
    return next(
        (m for m in open_marks if m.cause == "source" and m.section_key == DOCUMENT_KEY), None
    )


@dataclass
class LinkWave:
    """One wave's edges and source marks, read once and planned in memory."""

    org: str
    at: datetime
    edges: dict[DocKey, dict[str, LinkRow]] = field(default_factory=dict)  # edge id -> newest
    marks: dict[DocKey, Mark] = field(default_factory=dict)  # the source mark, as planned
    read: dict[DocKey, Mark] = field(default_factory=dict)  # the open source mark as read
    closed: list[tuple[DocKey, Mark]] = field(default_factory=list)  # closed, then reopened
    identities: dict[DocKey, DocIdentity] = field(default_factory=dict)
    actors: dict[DocKey, str] = field(default_factory=dict)
    touched_edges: dict[DocKey, set[str]] = field(default_factory=lambda: defaultdict(set))
    touched_marks: set[DocKey] = field(default_factory=set)
    outcomes: dict[DocKey, LinkOutcome] = field(default_factory=dict)

    async def load(
        self, docs: Collection[DocKey], open_marks: Mapping[DocKey, Sequence[Mark]] | None = None
    ) -> None:
        """The live derived_from edges and the open source mark of `docs` not loaded yet:
        one statement each, with no marks read when the caller holds them (`open_marks`,
        every open mark of each document)."""
        new = sorted(set(docs) - set(self.edges))
        if not new:
            return
        if open_marks is None:
            rows, read = await asyncio.gather(
                document_links.of_documents(self.org, new),
                document_marks.open_of_documents(self.org, new),
            )
            open_marks = read
        else:
            rows = await document_links.of_documents(self.org, new)
        for k in new:
            self.edges[k] = {}
        for r in rows:
            self.edges[(r["namespace"], r["source_uri"])][r["edge_id"]] = r
        for k in new:
            if (m := _source_mark(open_marks.get(k, ()))) is not None:
                self.marks[k] = self.read[k] = m

    def live(self, key: DocKey) -> list[EdgeFacts]:
        return [
            document_links.facts(r)
            for r in self.edges.get(key, {}).values()
            if r["tombstoned_at"] is None
        ]

    def open_parts(self, key: DocKey) -> set[str]:
        m = self.marks.get(key)
        return {p["key"] for p in marks.open_parts(m)} if m is not None and m.open else set()

    def compose(self, key: DocKey, diff: LinkDiff, *, actor: str, close: Close) -> None:
        """Apply `diff` to the state the wave holds for `key`: its edge versions, then the
        source parts it raises, then those it closes."""
        if diff.empty():
            return
        self.actors[key] = actor
        for w in diff.writes:
            self._write_edge(key, w, actor)
        if diff.raise_parts:
            self._raise(key, diff.raise_parts)
        for how, ids in sorted(diff.close.items()):
            m = self.marks.get(key)
            if ids and m is not None and m.open:
                if (closed := marks.close_parts(m, ids, replace(close, how=how))) is not None:
                    self._set_mark(key, closed)

    def _write_edge(self, key: DocKey, w: EdgeWrite, actor: str) -> None:
        identity = self.identities[key]
        fields = dict(w.fields) | identity._asdict() | {"actor": actor}
        if w.end:
            fields["tombstoned_at"] = self.at
        if w.prior is None:
            row = document_links.link_row(
                org=self.org, namespace=key[0], source_uri=key[1], **fields
            )
        else:
            row = document_links.link_row(self.edges[key][w.prior.edge_id], **fields)
        self.edges[key][row["edge_id"]] = row
        self.touched_edges[key].add(row["edge_id"])

    def _raise(self, key: DocKey, changes: Sequence[PartChange]) -> None:
        current = self.marks.get(key)
        opener = rules.opener(changes)
        mark_id = (
            marks.episode_id(
                self.org, *key, DOCUMENT_KEY, rules.SOURCE_CAUSE, marks.opened_by(opener)
            )
            if opener is not None
            else ""
        )
        raised = marks.raise_parts(
            current if current is not None and current.open else None,
            marks.opening_order(changes, {}),
            namespace=key[0],
            source_uri=key[1],
            cause=rules.SOURCE_CAUSE,
            section_key=DOCUMENT_KEY,
            section_path=(),
            section_sha256="",
            at=self.at,
            mark_id=mark_id,
        )
        if raised is not None:
            self._set_mark(key, raised)

    def _set_mark(self, key: DocKey, new: Mark) -> None:
        current = self.marks.get(key)
        if current is not None and current.mark_id != new.mark_id and key in self.touched_marks:
            self.closed.append((key, current))  # a new episode after one this wave closed
        self.marks[key] = new
        self.touched_marks.add(key)

    def transitions(self, key: DocKey) -> list[tuple[Mark | None, Mark]]:
        """The source mark versions this wave writes for `key`, each with the open version
        read (None for a new episode)."""
        read = self.read.get(key)
        planned = [m for k, m in self.closed if k == key]
        if key in self.touched_marks:
            planned.append(self.marks[key])
        return [
            (read if read is not None and read.mark_id == m.mark_id else None, m) for m in planned
        ]

    def outcome(self, key: DocKey, *, changed: bool) -> LinkOutcome:
        before = [self.read[key]] if key in self.read else []
        cleared, still = mark_refs.settled(before, self.transitions(key), [])
        return LinkOutcome(cleared, still, changed)

    def to_plan(self) -> WavePlan:
        """Each touched mark's versions and each touched edge's newest row, once."""
        plan = WavePlan()
        for key in sorted(set(self.touched_edges) | self.touched_marks):
            plan.links += [self.edges[key][eid] for eid in sorted(self.touched_edges.get(key, ()))]
            for before, after in self.transitions(key):
                plan.marks.add(
                    self.org,
                    self.identities[key],
                    before=before,
                    after=after,
                    actor=self.actors[key],
                )
        return plan


def _rebuild_close(item: LinkItem, at: datetime) -> Close:
    return Close(
        how="rebuilt",
        by=item.actor,
        by_kind=marks.actor_kind(item.actor),
        channel=item.channel,
        at=at,
        revision=item.row.revision if item.row is not None else 0,
    )


def _item_diff(
    wave: LinkWave, item: LinkItem, heads: Mapping[link_targets.Address, TargetHead]
) -> LinkDiff:
    """What one held write does to its own edges: its sent list, a restore's observation,
    and the identity its live edges take."""
    current = wave.live(item.key)
    diff = LinkDiff()
    if (sent := item.sent()) is not None:
        diff += rules.plan_derived(current, sent, wave.open_parts(item.key), new_id=_new_edge_id)
    elif item.revived:
        diff += rules.observe_all(
            current, {e.edge_id: heads.get((e.target_namespace, e.target_uri)) for e in current}
        )
    if item.identity_moved:
        written = {w.prior.edge_id for w in diff.writes if w.prior is not None}
        diff += LinkDiff(tuple(EdgeWrite(e, {}) for e in current if e.edge_id not in written))
    return diff


async def plan_links(
    wave: LinkWave, items: Sequence[LinkItem], open_marks: Mapping[DocKey, Sequence[Mark]]
) -> None:
    """Plan the edges and source marks of `items`, documents the caller holds, whose open
    marks it read (`open_marks`): one read of their edges, one heads read for restored
    documents, then the pure diffs, composed into `wave` with each item's outcome.
    Inserts nothing; most writes read nothing."""
    held = [i for i in items if not i.quick]
    if not held:
        return
    with sequential_reads():
        await wave.load([i.key for i in held], open_marks)
        revived = {
            (e.target_namespace, e.target_uri)
            for i in held
            if i.revived and i.links is None
            for e in wave.live(i.key)
            if e.target_key
        }
        heads = await link_targets.heads(wave.org, revived) if revived else {}
    for item in held:
        row = item.row or item.prior
        assert row is not None  # a held item names a stored or deleted document
        wave.identities[item.key] = _identity(row)
        diff = _item_diff(wave, item, heads)
        wave.compose(item.key, diff, actor=item.actor, close=_rebuild_close(item, wave.at))
        wave.outcomes[item.key] = wave.outcome(item.key, changed=not diff.empty())


def source_changed(prior: DocumentRow | None, row: DocumentRow | None) -> bool:
    """Whether the pages built from a document must be observed: it went or came back,
    or it has a new live revision, which `observe` compares with the title and text each
    page used. The prior row's hash is no guide: a title edit (`knowledge.update_metadata`)
    changes it and keeps the revision. A first write of an address changes nothing: no
    edge names an address that never held a document (`link_targets.resolve`)."""
    if prior is None:
        return False
    was = prior.superseded_at is None
    now = row is not None and row.superseded_at is None
    if was != now:
        return True
    return now and row is not None and row.revision != prior.revision


def _new_head(item: LinkItem) -> TargetHead:
    if item.row is not None:
        r = item.row
        return TargetHead(r.revision, r.content_sha256, r.user_id, r.superseded_at is not None)
    assert item.prior is not None
    p = item.prior
    return TargetHead(p.revision, p.content_sha256, p.user_id, True)


async def source_changes(org: str, items: Sequence[LinkItem]) -> dict[DocKey, list[Effect]]:
    """The pages built from every item with a new revision or that went or came back: one
    reverse read for all of them, grouped by page, each with the source's new head."""
    changed = {i.key: _new_head(i) for i in items if source_changed(i.prior, i.row)}
    if not changed:
        return {}
    edges = await document_links.naming(
        org, list(changed), kind="derived_from", limit=document_links.NAMING_MAX
    )
    out: dict[DocKey, list[Effect]] = defaultdict(list)
    for e in edges:
        head = changed[(e["target_namespace"], e["target_uri"])]
        out[(e["namespace"], e["source_uri"])].append(
            ObserveEdges(frozenset({e["edge_id"]}), {e["edge_id"]: head})
        )
    return dict(out)


def _effect_diff(
    wave: LinkWave,
    key: DocKey,
    effect: Effect,
    heads: Mapping[link_targets.Address, TargetHead],
) -> LinkDiff:
    """One effect on the state the wave holds for `key`."""
    edges = [e for e in wave.live(key) if e.edge_id in effect.edge_ids]
    if isinstance(effect, ReindexEdges):
        return LinkDiff(tuple(EdgeWrite(e, {}) for e in edges))
    by_edge = {
        e.edge_id: effect.heads[e.edge_id]
        if e.edge_id in effect.heads
        else heads.get((e.target_namespace, e.target_uri))
        for e in edges
    }
    return rules.observe_all(edges, by_edge)


def _unread_targets(
    wave: LinkWave, effects: Mapping[DocKey, Sequence[Effect]]
) -> set[link_targets.Address]:
    """The sources an ObserveEdges names without a head."""
    return {
        (e.target_namespace, e.target_uri)
        for key, group in effects.items()
        for eff in group
        if isinstance(eff, ObserveEdges)
        for e in wave.live(key)
        if e.edge_id in eff.edge_ids and e.edge_id not in eff.heads and e.target_key
    }


async def _effects_plan(
    org: str, docs: list[DocKey], effects: Mapping[DocKey, Sequence[Effect]], actor: str
) -> WavePlan:
    """One claimed wave of `write_effects`: read once, every effect composed. An
    observation of a page that is not live is skipped (its edges wait, inert)."""
    wave = LinkWave(org, naive_utc_now_ms())
    await wave.load(docs)
    live = await link_targets.document_heads(org, docs)
    mine = {d: effects[d] for d in docs}
    unread = _unread_targets(wave, mine)
    heads = await link_targets.heads(org, unread) if unread else {}
    close = Close(
        how="rebuilt", by=actor, by_kind=marks.actor_kind(actor), channel="worker", at=wave.at
    )
    for d in docs:
        rows = list(wave.edges.get(d, {}).values())
        if not rows:
            continue
        wave.identities[d] = document_marks.identity_of(rows[0])
        for eff in mine[d]:
            if isinstance(eff, ObserveEdges) and d not in live:
                continue
            wave.compose(d, _effect_diff(wave, d, eff, heads), actor=actor, close=close)
    return wave.to_plan()


async def write_effects(
    org: str,
    effects: Mapping[DocKey, Sequence[Effect]],
    *,
    limit: int | None = INLINE_DOCS_MAX,
    actor: str,
) -> EffectsResult:
    """Write the effects on other documents: the first `limit` (None: all) in claim waves,
    each read once under its claims (a document this task already holds is planned
    without a take); those past the limit and those another holder kept go to the
    reconcile as focus items, which observes them within a pass or two."""
    targets = sorted(effects)
    inline = targets if limit is None else targets[:limit]
    written = raised = 0

    async def plan(docs: list[DocKey]) -> WavePlan:
        nonlocal written, raised
        p = await _effects_plan(org, docs, effects, actor)
        written += len({(r["namespace"], r["source_uri"]) for r in p.links})
        raised += p.marks.raised
        return p

    busy = await mark_writes.for_each_claimed_wave(org, inline, plan, wave_max=EFFECT_WAVE_MAX)
    queued = targets[len(inline) :] + busy
    if queued:
        # the reconcile imports document_effects, which imports this module
        from server.knowledge.app import anchor_reconcile

        log.debug("document links: %d documents queued for the reconcile", len(queued))
        await anchor_reconcile.focus(org, documents=queued)
    return EffectsResult(
        left=len(targets) - len(inline), busy=len(busy), written=written, raised=raised
    )


def _part_name(row: LinkRow | None, readable: set[link_targets.Address]) -> str:
    if row is None or not row["target_key"]:
        return UNAVAILABLE
    target = (row["target_namespace"], row["target_uri"])
    return f"knowledge:{target[0]}/{target[1]}" if target in readable else UNREADABLE


def _with_parts(ref: MarkRef, name: Callable[[str], str]) -> MarkRef:
    if ref.cause != "source":
        return ref
    return ref.model_copy(update={"parts": [name(p) for p in ref.parts]})


def unnamed(groups: Sequence[tuple[DocKey, Sequence[MarkRef]]]) -> list[list[MarkRef]]:
    """Each group's refs, every source part named `source:unavailable`: what a write
    answers when the naming read failed, which names no source."""
    return [[_with_parts(r, lambda _: UNAVAILABLE) for r in refs] for _, refs in groups]


async def named(
    org: str,
    groups: Sequence[tuple[DocKey, Sequence[MarkRef]]],
    known: Mapping[DocKey, Mapping[str, LinkRow]],
) -> list[list[MarkRef]]:
    """Each group's refs, its source parts named as the caller may know of them: the
    source's address when they read it, else `source:unreadable`, `source:unavailable`
    once it is gone. The edges of a document `known` does not hold are read, every
    version; nothing is read when no ref is a source mark's."""
    wanted = sorted({k for k, refs in groups if any(r.cause == "source" for r in refs)})
    if not wanted:
        return [list(refs) for _, refs in groups]
    rows = {eid: r for k in wanted if k in known for eid, r in known[k].items()}
    missing = [k for k in wanted if k not in known]
    if missing:
        read = await document_links.of_documents(org, missing, include_ended=True)
        rows |= {r["edge_id"]: r for r in read}
    targets = {(r["target_namespace"], r["target_uri"]) for r in rows.values() if r["target_key"]}
    readable = await link_targets.readable(org, targets) if targets else set()

    def name(part: str) -> str:
        return _part_name(rows.get(part), readable)

    return [[_with_parts(r, name) for r in refs] for _, refs in groups]


async def carry_on_move(
    src: DocumentRow, dst: DocumentRow, *, actor: str, at: datetime
) -> tuple[list[LinkRow], dict[str, str]]:
    """knowledge.move: src's live derived_from edges as dst's, under new edge ids and
    dst's identity, every target field and state kept, with an end version of each edge
    dst still holds (a deleted document's there, inert until the move lands on it); and
    old edge id -> new, which the carried source mark's parts take.
    `anchoring.carry_code_state` writes both in its wave; src's own edges stay, inert,
    with the deleted document."""
    here, there = (src.namespace, src.source_uri), (dst.namespace, dst.source_uri)
    with sequential_reads():
        rows = await document_links.of_documents(src.org, [here, there])
    held = [r for r in rows if (r["namespace"], r["source_uri"]) == here]
    ids = {r["edge_id"]: _new_edge_id() for r in held}
    copies = [
        document_links.link_row(
            r,
            namespace=dst.namespace,
            source_uri=dst.source_uri,
            edge_id=ids[r["edge_id"]],
            actor=actor,
            **_identity(dst)._asdict(),
        )
        for r in held
    ]
    ended = [
        document_links.link_row(r, actor=actor, tombstoned_at=at)
        for r in rows
        if (r["namespace"], r["source_uri"]) == there
    ]
    return copies + ended, ids
