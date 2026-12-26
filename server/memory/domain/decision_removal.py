"""What a removal of some of a mined decision's sources does to each of its versions
(docs/architecture/decision-lineage.md, "A removal, version by version"): which versions
are purged, retired, kept with their source gone or kept as they are, which people fields
leave with a removed author's source, which version is current after, and what becomes
of each edge. Pure: no I/O."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from server.knowledge.domain.removals import PRIVACY_CAUSES, TERMS_CAUSES
from server.memory.domain.decision_people import field_keys, sourced_fields
from server.memory.domain.decision_versions import (
    VersionRead,
    VersionStamp,
    oldest_first,
    supports,
)
from server.memory.domain.lineage import AUTHOR_STANCES, SUPPORTING_STATES, LineageEdge

DocRef = tuple[str, str]  # (doc_namespace, source_uri)
# What a removal does to one version (`decide_versions`). `rederive`: a removed author's
# source gave it its words while another source still supports it; it goes as `purge`
# does, so no word of the removed source stays.
VersionAction = Literal["purge", "rederive", "retire", "keep_source_gone", "keep"]
_GOES: tuple[VersionAction, ...] = ("purge", "rederive")
_STAYS: tuple[VersionAction, ...] = ("keep_source_gone", "keep")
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
    scrub: tuple[int, ...]  # memory versions holding only text of versions that go
    untagged: tuple[str, ...]  # person keys whose people tags leave the memory row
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
    def moves(self) -> bool:
        """The memory row moves off the active version to another that stays."""
        return self.move_row and self.current not in (None, self.active)

    @property
    def restamped(self) -> tuple[VersionStep, ...]:
        """The kept versions whose record changes: people fields emptied or marked."""
        return tuple(
            s for s in self.steps if s.action == "keep_source_gone" and (s.cleared or s.source_gone)
        )

    @property
    def idle(self) -> bool:
        """No version, proposal or dropped or released edge to write: only the kept edges
        may still differ from what is stored, which their writer compares."""
        return not (
            self.purged
            or self.retired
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
    rederived: Collection[str] = (),
) -> VersionPlan:
    """The plan for one decision's `versions` (the version reader's, proposals included)
    once the documents of `out` (address → cause) left it: removed when the cause is a
    privacy cause, gone otherwise. `edges` are the decision's own edges that are not
    deleted; `frozen` names, by record id, why a person or a process stands behind a
    version, which a provider's terms do not hear for a version a terms removal strips;
    a version of `rederived` (derived again from its remaining sources) counts each of its
    sources as its author.

    Per version: its sources are the edges that support it (`decision_versions.supports`);
    it is live while one at a document left is `live`, `kept` or `retired` (released with
    the plan), and stripped when one is at a removed document, by an author when that
    one's stance is in `AUTHOR_STANCES`. Frozen, it stays: `keep_source_gone` when it lost
    its last live source or an author, the people fields that author's source gave it
    (`stated`, `field`) emptied; else `keep`. Not frozen and not live, it is purged when
    stripped or, under a privacy removal, when no edge supports it, else retired. Live and
    stripped by an author, `rederive`; else `keep`. The current version is the one said
    latest of those that stay, ingest time breaking a tie, as the settle picks it."""
    removed = {at for at, c in out.items() if c in PRIVACY_CAUSES}
    cause = next((c for c in out.values() if c in PRIVACY_CAUSES), next(iter(out.values()), ""))
    held = [v for v in versions if not v.proposal]
    active = next((v.version_id for v in held if v.status == "active"), None)
    by_id = {v.version_id: v for v in held}
    steps: list[VersionStep] = []
    for v in held:
        sources = [e for e in edges if supports(e, v.version_id, active_id=active)]
        live = any(e.state in _SUPPORTING and e.address not in out for e in sources)
        stripped = [e for e in sources if e.address in removed]
        by_author = bool(stripped) and (
            v.version_id in rederived or any(e.stance in AUTHOR_STANCES for e in stripped)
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
                )
            )
        elif not live:
            goes = bool(stripped) or (bool(removed) and not sources)
            steps.append(VersionStep(v.version_id, "purge" if goes else "retire", live))
        else:
            steps.append(
                VersionStep(v.version_id, "rederive" if by_author else "keep", live, cleared)
            )
    staying = [by_id[s.record_id] for s in steps if s.action in _STAYS]
    order = oldest_first([VersionStamp(v.version_id, v.said_at, v.ingested_at) for v in staying])
    current = order[-1].record_id if order else None
    held_by = next((s.frozen for s in steps if s.record_id == active and s.action in _STAYS), "")
    kept, dropped, released = _edge_fates(edges, out, steps, active)
    return VersionPlan(
        cause=cause,
        terms=any(c in TERMS_CAUSES for c in out.values()),
        steps=tuple(steps),
        current=current,
        active=active,
        move_row=not held_by,
        scrub=_scrub(by_id, steps),
        untagged=_untagged(by_id, steps, current),
        proposals=tuple(
            v.version_id
            for v in versions
            if v.proposal and any((e.doc_namespace, e.source_uri) in removed for e in v.edges)
        ),
        kept=kept,
        dropped=dropped,
        released=released,
    )


def _scrub(by_id: Mapping[str, VersionRead], steps: Sequence[VersionStep]) -> tuple[int, ...]:
    """The memory versions holding the text of a version that goes and of none that is
    left (retired versions keep their history)."""
    going = {n for s in steps if s.action in _GOES for n in by_id[s.record_id].memory_versions}
    left = {n for s in steps if s.action not in _GOES for n in by_id[s.record_id].memory_versions}
    return tuple(sorted(going - left))


def _untagged(
    by_id: Mapping[str, VersionRead], steps: Sequence[VersionStep], current: str | None
) -> tuple[str, ...]:
    """The person keys whose people tags leave the row: of the fields a kept version
    empties and of every person of a version that goes, but those the current version
    still names."""
    keys: list[str] = []
    for s in steps:
        people = by_id[s.record_id].people
        if s.action in _GOES:
            keys += field_keys(people, ("decision_maker", "owner"))
        elif s.cleared:
            keys += field_keys(people, s.cleared)
    if current is not None:
        step = next(s for s in steps if s.record_id == current)
        kept = {"decision_maker", "owner"} - set(step.cleared)
        keys = [k for k in keys if k not in field_keys(by_id[current].people, kept)]
    return tuple(sorted(set(keys)))


def _edge_fates(
    edges: Sequence[LineageEdge],
    out: Mapping[DocRef, str],
    steps: Sequence[VersionStep],
    active: str | None,
) -> tuple[tuple[KeptEdge, ...], tuple[LineageEdge, ...], tuple[LineageEdge, ...]]:
    """Each edge at a removed or gone document is `kept` when it supports a version kept
    with no live source left, with that version's frozen reason (the latest such
    version's) and the document's cause, and dropped otherwise, never written `retired`:
    a `retired` own edge under a served row reads as a person's restore. An edge at a
    document left that supports only versions that go is dropped, since it would name no
    record (the document's next mining places it again); else a `kept` or `retired` one
    is released."""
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
        keeper = [
            s.frozen
            for s in steps
            if s.action in _STAYS
            and s.frozen
            and not s.live
            and supports(e, s.record_id, active_id=active)
        ]
        if keeper:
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
]
