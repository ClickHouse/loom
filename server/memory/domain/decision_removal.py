"""What a removal of some of a mined decision's sources does to each of its versions
(docs/architecture/decision-lineage.md, "A removal, version by version"): which versions
are purged, retired, stripped for their remaining sources to state again, kept with their
source gone or kept as they are, which people fields leave with a removed author's source,
which version is current after, and what becomes of each edge; and the purge of a stripped
version its remaining sources did not state again in time (`expiry_plan`). Pure: no I/O."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal

from server.knowledge.domain.removals import PRIVACY_CAUSES, TERMS_CAUSES
from server.memory.domain.decision_people import people_tags, sourced_fields
from server.memory.domain.decision_schema import is_people_tag
from server.memory.domain.decision_versions import (
    VersionRead,
    VersionStamp,
    active_version,
    oldest_first,
    supports,
)
from server.memory.domain.lineage import (
    AUTHOR_STANCES,
    DOCUMENT_RESTORE,
    RESTORED,
    SUPPORTING_STATES,
    LineageEdge,
    restore_marked,
)

DocRef = tuple[str, str]  # (doc_namespace, source_uri)
# What a removal does to one version (`decide_versions`). `rederive`: a removed author's
# source gave it its words while another source still supports it; it stays, its words and
# the people fields that source gave it emptied in the removal's pass, until the remaining
# sources' words state it again (`decision_rederive`), so no word of the removed source
# stays. One that may not be written again that way goes as `purge` does.
VersionAction = Literal["purge", "rederive", "retire", "keep_source_gone", "keep"]
_GOES: tuple[VersionAction, ...] = ("purge",)
_STAYS: tuple[VersionAction, ...] = ("keep_source_gone", "keep", "rederive")
# The versions whose text leaves the memory rows: those that go and those stripped.
_TEXT_GOES: tuple[VersionAction, ...] = ("purge", "rederive")
# The states of an edge at a document left that supports its versions: a `retired` one
# is released with the plan.
_SUPPORTING: tuple[str, ...] = (*SUPPORTING_STATES, "retired")


@dataclass(frozen=True, slots=True)
class VersionStep:
    record_id: str
    action: VersionAction
    live: bool  # a live source still supports it
    # The people fields a removed author's source gave the version: emptied on a kept
    # one, gone with the record of one re-derived.
    cleared: tuple[str, ...] = ()
    # Mark the kept version's record `source_gone`: no live source is left, and it is not
    # marked yet.
    source_gone: bool = False
    frozen: str = ""  # why a person or a process stands behind it; '' for none
    # Take the `source_gone` mark off the version's record: it stays with a live source, a
    # source it got back outside the cascade (a placement, or an older build's release).
    source_back: bool = False
    # The live sources left of a version a removed author's source gave its words, which
    # may state it again (`rederive`), whatever its action; () for any other version and
    # under a provider's terms, which purge such a version.
    remaining: tuple[DocRef, ...] = ()


@dataclass(frozen=True, slots=True)
class KeptEdge:
    edge: LineageEdge
    kept_by: str
    cause: str


@dataclass(frozen=True, slots=True)
class VersionPlan:
    # The removal's cause: its first privacy cause, else the first gone document's.
    cause: str
    terms: bool  # a provider's terms took one of the documents (`TERMS_CAUSES`)
    steps: tuple[VersionStep, ...]  # one per held version, oldest first
    current: str | None  # the version said latest of those that stay; None for none
    active: str | None  # the active version as read; None for none
    # The memory row moves to the current version: False while a person or a process
    # stands behind the active version, which stays.
    move_row: bool
    # The memory versions holding only text of versions that go or are stripped, and
    # those an earlier pass of the removal found holding such text before its strip
    # (`prior_scrub`).
    scrub: tuple[int, ...]
    stale_tags: tuple[str, ...]  # the memory row's people tags the current version lacks
    proposals: tuple[str, ...]  # the proposals a removed source stated
    kept: tuple[KeptEdge, ...]  # edges at a removed or gone document a kept version keeps
    # The other edges at a removed or gone document, and those at a document left that
    # support only versions that go.
    dropped: tuple[LineageEdge, ...]
    released: tuple[LineageEdge, ...]  # the other `kept` or `retired` edges at a live document

    def ids(self, *actions: VersionAction) -> tuple[str, ...]:
        return tuple(s.record_id for s in self.steps if s.action in actions)

    @property
    def purged(self) -> tuple[str, ...]:
        return self.ids(*_GOES)

    @property
    def retired(self) -> tuple[str, ...]:
        return self.ids("retire")

    @property
    def rederived(self) -> tuple[VersionStep, ...]:
        """The versions stripped in the removal's pass and written again later."""
        return tuple(s for s in self.steps if s.action == "rederive")

    @property
    def restatable_steps(self) -> tuple[VersionStep, ...]:
        """The versions the remaining sources may write again, queued or not."""
        return tuple(s for s in self.steps if s.remaining)

    @property
    def moves(self) -> bool:
        """The memory row moves off the active version to another that stays."""
        return self.move_row and self.current not in (None, self.active)

    @property
    def restamped(self) -> tuple[VersionStep, ...]:
        """The kept versions whose record changes: people fields emptied, or the mark set
        or taken off."""
        return tuple(
            s
            for s in self.steps
            if (s.action == "keep_source_gone" and (s.cleared or s.source_gone)) or s.source_back
        )

    @property
    def idle(self) -> bool:
        """No version, proposal or dropped or released edge to write: only the kept edges
        may still differ from what is stored, which their writer compares."""
        return not (
            self.purged
            or self.retired
            or self.rederived
            or self.restamped
            or self.proposals
            or self.dropped
            or self.released
        )


def decide_versions(
    versions: Sequence[VersionRead],
    edges: Sequence[LineageEdge],
    out: Mapping[DocRef, str],
    *,
    frozen: Mapping[str, str],
    row_tags: Collection[str] = (),
    queued_ids: Collection[str] = (),
    restated_ids: Collection[str] = (),
    prior_scrub: Collection[int] = (),
) -> VersionPlan:
    """The plan for one decision's `versions` (the version reader's, proposals included)
    once the documents of `out` (address → cause) left it: removed when the cause is a
    privacy cause, gone otherwise. `edges` are the decision's own edges that are not
    deleted; `frozen` names, by record id, why a person or a process stands behind a
    version, which a provider's terms do not hear for a version a terms removal strips;
    `row_tags` are the memory row's tags; `queued_ids` names the versions the remaining
    sources may write again (`decision_rederive.rederivable`), and `restated_ids` those
    they wrote again for this removal already, in a pass of it that stopped before its
    edges. `prior_scrub` names the memory versions an earlier pass of the removal read as
    holding only text of versions that go or are stripped (`Rederivation.scrub`): its
    strip changed a version's statement, so this read no longer finds them that
    version's, and they are scrubbed whatever its fate now. A version derived again from
    its remaining sources (`rederived`) counts each of its sources as its author.

    Per version: its sources are the edges that support it (`decision_versions.supports`);
    it is live while one at a document left is `live`, `kept` or `retired` (released with
    the plan), and stripped when one is at a removed document, by an author when that
    one's stance is in `AUTHOR_STANCES`. Frozen, it stays: `keep_source_gone` when it lost
    its last live source or an author, the people fields that author's source gave it
    (`stated`, `field`) emptied; else `keep`. Not frozen and not live, it is purged when
    stripped or, under a privacy removal, when no edge supports it, else retired. Live and
    stripped by an author, `keep` when `restated_ids` names it (its words are its
    remaining sources' now), else `rederive` when `queued_ids` names it, else purged, its
    live sources left named either way (`remaining`) unless a provider's terms stripped
    it; else `keep`. A version that stays live loses its `source_gone` mark
    (`source_back`). The current version is the one said latest of those that stay, a
    `rederive` one included, ingest time breaking a tie, as the settle picks it."""
    removed = {at for at, c in out.items() if c in PRIVACY_CAUSES}
    cause = next((c for c in out.values() if c in PRIVACY_CAUSES), next(iter(out.values()), ""))
    held = [v for v in versions if not v.proposal]
    active = active_version(held)
    by_id = {v.version_id: v for v in held}
    steps: list[VersionStep] = []
    for v in held:
        sources = [e for e in edges if supports(e, v.version_id, active_id=active)]
        live = any(e.state in _SUPPORTING and e.address not in out for e in sources)
        stripped = [e for e in sources if e.address in removed]
        by_author = bool(stripped) and (
            v.rederived or any(e.stance in AUTHOR_STANCES for e in stripped)
        )
        terms = any(out[e.address] in TERMS_CAUSES for e in stripped)
        reason = "" if terms else frozen.get(v.version_id, "")
        cleared = sourced_fields(v.people) if by_author else ()
        if reason:
            gone = not live
            action: VersionAction = "keep_source_gone" if gone or by_author else "keep"
            steps.append(
                VersionStep(
                    v.version_id,
                    action,
                    live,
                    cleared,
                    source_gone=gone and not v.source_gone,
                    frozen=reason,
                    source_back=live and v.source_gone,
                )
            )
        elif not live:
            goes = bool(stripped) or (bool(removed) and not sources)
            steps.append(VersionStep(v.version_id, "purge" if goes else "retire", live))
        elif by_author and not terms and v.version_id in restated_ids:
            steps.append(VersionStep(v.version_id, "keep", live, source_back=v.source_gone))
        elif by_author:
            left = () if terms else _left(sources, out)
            action = "rederive" if left and v.version_id in queued_ids else "purge"
            steps.append(VersionStep(v.version_id, action, live, cleared, remaining=left))
        else:
            steps.append(VersionStep(v.version_id, "keep", live, source_back=v.source_gone))
    staying = [by_id[s.record_id] for s in steps if s.action in _STAYS]
    order = oldest_first([VersionStamp(v.version_id, v.said_at, v.ingested_at) for v in staying])
    current = order[-1].record_id if order else None
    held_by = next((s.frozen for s in steps if s.record_id == active and s.action in _STAYS), "")
    kept, dropped, released = _edge_fates(edges, out, steps, active, restore_marked(edges))
    return VersionPlan(
        cause=cause,
        terms=any(c in TERMS_CAUSES for c in out.values()),
        steps=tuple(steps),
        current=current,
        active=active,
        move_row=not held_by,
        scrub=_scrub(by_id, steps, prior_scrub),
        stale_tags=_stale_tags(by_id, steps, current, row_tags),
        proposals=tuple(
            v.version_id
            for v in versions
            if v.proposal and any(e.address in removed for e in v.edges)
        ),
        kept=kept,
        dropped=dropped,
        released=released,
    )


def _marks_restore(edge: LineageEdge) -> bool:
    """Whether the own `edge` of a served row carries a person's restore of the row, when
    the row's own edges mark one (`lineage.restore_marked`): `retired` with no document
    restore's stamp, or `kept` for that restore."""
    if edge.state == "retired":
        return edge.kept_by != DOCUMENT_RESTORE
    return (edge.state, edge.kept_by) == ("kept", RESTORED)


def expiry_plan(
    versions: Sequence[VersionRead],
    edges: Sequence[LineageEdge],
    expired: Collection[str],
    *,
    cause: str,
    row_tags: Collection[str] = (),
    prior_scrub: Collection[int] = (),
) -> VersionPlan:
    """The plan that purges the stripped versions `expired` (record ids) whose remaining
    sources did not state them again by their deadline: every other version stays as it
    is, the current one is the latest said of them, and the memory row moves to it when
    it held an expired one. The edges that support only expired versions are dropped,
    since they would name no record. `prior_scrub`: the memory versions the removal's
    pass read as holding their words before it stripped them, scrubbed with the rest
    (`decide_versions`)."""
    held = [v for v in versions if not v.proposal]
    active = active_version(held)
    by_id = {v.version_id: v for v in held}
    steps = tuple(
        VersionStep(v.version_id, "purge" if v.version_id in expired else "keep", True)
        for v in held
    )
    staying = [by_id[s.record_id] for s in steps if s.action in _STAYS]
    order = oldest_first([VersionStamp(v.version_id, v.said_at, v.ingested_at) for v in staying])
    current = order[-1].record_id if order else None
    dropped = []
    for e in edges:
        named = [s.action for s in steps if supports(e, s.record_id, active_id=active)]
        if named and all(a in _GOES for a in named):
            dropped.append(e)
    return VersionPlan(
        cause=cause,
        terms=False,
        steps=steps,
        current=current,
        active=active,
        move_row=active is None or active in expired,
        scrub=_scrub(by_id, steps, prior_scrub),
        stale_tags=_stale_tags(by_id, steps, current, row_tags),
        proposals=(),
        kept=(),
        dropped=tuple(dropped),
        released=(),
    )


def narrowing_plan(
    versions: Sequence[VersionRead],
    edges: Sequence[LineageEdge],
    leaving: Collection[DocRef],
    *,
    moved: Collection[str],
    rederived: Mapping[str, tuple[DocRef, ...]],
    cause: str,
    row_tags: Collection[str] = (),
) -> VersionPlan:
    """The plan of the collection's side of a narrowing, once the mirror holds a copy of
    every version it changes (`decision_split`): the versions `moved` are purged; those of
    `rederived` are stripped of their texts and of the people fields a source gave them,
    each for the documents it names to state it again; every other version stays as it is.
    The current version is the latest said of those that stay, and the memory row moves to
    it when the active version moved or is stripped (`moves_row`). Every edge at a
    document of `leaving` (the narrowing source's, whose edges went with the copies) is
    dropped, and so is an edge that supports only versions purged, which would name no
    record; so are the proposals a document of `leaving` stated."""
    held = [v for v in versions if not v.proposal]
    active = active_version(held)
    by_id = {v.version_id: v for v in held}
    steps: list[VersionStep] = []
    for v in held:
        if v.version_id in moved:
            steps.append(VersionStep(v.version_id, "purge", False))
        elif v.version_id in rederived:
            cleared = sourced_fields(v.people)
            steps.append(
                VersionStep(
                    v.version_id, "rederive", True, cleared, remaining=rederived[v.version_id]
                )
            )
        else:
            steps.append(VersionStep(v.version_id, "keep", True))
    staying = [by_id[s.record_id] for s in steps if s.action in _STAYS]
    order = oldest_first([VersionStamp(v.version_id, v.said_at, v.ingested_at) for v in staying])
    current = order[-1].record_id if order else None
    dropped = []
    for e in edges:
        if e.state == "deleted":
            continue
        named = [s.action for s in steps if supports(e, s.record_id, active_id=active)]
        if e.address in leaving or (named and all(a in _GOES for a in named)):
            dropped.append(e)
    return VersionPlan(
        cause=cause,
        terms=False,
        steps=tuple(steps),
        current=current,
        active=active,
        move_row=moves_row(active, moved, rederived),
        scrub=_scrub(by_id, steps, ()),
        stale_tags=_stale_tags(by_id, steps, current, row_tags),
        proposals=tuple(
            v.version_id
            for v in versions
            if v.proposal and any(e.address in leaving for e in v.edges)
        ),
        kept=(),
        dropped=tuple(dropped),
        released=(),
    )


def moves_row(active: str | None, moved: Collection[str], rederived: Collection[str]) -> bool:
    """Whether a narrowing's settle (`narrowing_plan`) moves the memory row off the version
    it serves, the decision's `active` one (`active_version`): there is none, or it is
    purged (`moved`) or stripped to be stated again (`rederived`)."""
    return active is None or active in moved or active in rederived


def _left(sources: Sequence[LineageEdge], out: Mapping[DocRef, str]) -> tuple[DocRef, ...]:
    """The documents left whose edges still support a version of `sources`, in address
    order, each once."""
    return tuple(
        sorted({e.address for e in sources if e.state in _SUPPORTING and e.address not in out})
    )


def _scrub(
    by_id: Mapping[str, VersionRead], steps: Sequence[VersionStep], prior: Collection[int]
) -> tuple[int, ...]:
    """The memory versions holding the text of a version that goes or is stripped and of
    none whose text stays (retired versions keep their history), and the `prior` ones an
    earlier pass judged so before its strip."""
    going = {n for s in steps if s.action in _TEXT_GOES for n in by_id[s.record_id].memory_versions}
    left = {
        n for s in steps if s.action not in _TEXT_GOES for n in by_id[s.record_id].memory_versions
    }
    return tuple(sorted((going - left).union(prior)))


def _stale_tags(
    by_id: Mapping[str, VersionRead],
    steps: Sequence[VersionStep],
    current: str | None,
    row_tags: Collection[str],
) -> tuple[str, ...]:
    """The people tags among `row_tags` the current version does not hold once the fields
    its removed author's source gave it are emptied (`people_tags`): a tag names a person
    in one field, so a person the version still names in another loses the tag of the one
    emptied. Read off the row rather than the versions: a replay after the restamp
    emptied those fields finds the tags they left."""
    held: set[str] = set()
    if current is not None:
        step = next(s for s in steps if s.record_id == current)
        # Each emptied field is an optional one (`PEOPLE_FIELDS`), which holds None.
        emptied: dict[str, Any] = dict.fromkeys(step.cleared)
        held = set(people_tags(replace(by_id[current].people, **emptied)))
    return tuple(sorted({t for t in row_tags if is_people_tag(t)} - held))


def _edge_fates(
    edges: Sequence[LineageEdge],
    out: Mapping[DocRef, str],
    steps: Sequence[VersionStep],
    active: str | None,
    restored: bool,
) -> tuple[tuple[KeptEdge, ...], tuple[LineageEdge, ...], tuple[LineageEdge, ...]]:
    """Each edge at a removed or gone document is `kept` when it supports a version kept
    with no live source left, with that version's frozen reason (the latest such
    version's) and the document's cause, and dropped otherwise, never written `retired`:
    a served row whose own edges are all `retired` reads as a person's restore (R8). So
    while the row's own `edges` mark a person's restore (`restored`, from
    `lineage.restore_marked`), an own edge there that carries it (`_marks_restore`) is kept
    `restored` while a version it supports stays on a frozen reason, live or not: dropped,
    it would take the restore with it. A `retired` edge a document's restore left beside a
    live one carries none, and is kept or dropped as any other. An edge at a document left
    that supports only versions that go is dropped, since it would name no record (the
    document's next mining places it again); else a `kept` or `retired` one is released."""
    kept: list[KeptEdge] = []
    dropped: list[LineageEdge] = []
    released: list[LineageEdge] = []
    for e in edges:
        if e.address not in out:
            named = [s.action for s in steps if supports(e, s.record_id, active_id=active)]
            if named and all(a in _GOES for a in named):
                dropped.append(e)
            elif e.state in ("kept", "retired"):
                released.append(e)
            continue
        held = [
            s
            for s in steps
            if s.action in _STAYS and s.frozen and supports(e, s.record_id, active_id=active)
        ]
        keeper = [s.frozen for s in held if not s.live]
        if held and restored and _marks_restore(e):
            kept.append(KeptEdge(e, RESTORED, out[e.address]))
        elif keeper:
            kept.append(KeptEdge(e, keeper[-1], out[e.address]))
        else:
            dropped.append(e)
    return tuple(kept), tuple(dropped), tuple(released)


__all__ = [
    "DocRef",
    "KeptEdge",
    "VersionAction",
    "VersionPlan",
    "VersionStep",
    "decide_versions",
    "expiry_plan",
    "moves_row",
    "narrowing_plan",
]
