"""What a decision purge of the namespace's name alone left in its derived shadow
(docs/architecture/decision-lineage.md, "Residue in the derived shadow").

A labelled write stores an extractor decision in the namespace's derived shadow with its
identity, key and id, and leaves a tombstone under the namespace's name, where the
decision's edges stay. A purge that took the namespace's name alone (one a build N-1
replica ran, or one that ran before the purge took both names) deleted the rows there and
wrote the key's edges `deleted`, and left the rows in the shadow: the decision's text, its
history and copies, served to the shadow's readers. No candidate arm selects a key whose
edges all read `deleted`, so the cascade never judges it again.

The lineage worker's pass reads the shadow's extractor keys a page at a time by their
history, then the page's edges under the namespace (`decision_sources.shadow_keys`). A key
is residue when every one of its edges reads `deleted`, one of them names the memory id of
its newest version there, and that version is older than `SETTLE_NS` (the extractor writes
a row before its edges). The purges of this build leave a key's row in the shadow on
purpose only where a person or a process stands behind it (`decision_purge.purge_keys`'
`kept_there`: the cascade's and the expiry's delete, and a decision move's purge of its
source), and write why to `kept_by` of the edges they write `deleted`: a restore the row's
own `kept` edge records, whatever reason comes first, the one reason the row itself cannot
show, else the reason the row shows or, for a move's keep of a row whose author was not
read, `AUTHOR_UNREAD`. The pass keeps a key whose restore is marked while its row there is
served, and takes it once the row is tombstoned, rejected or gone; it judges any other kept
row from the row, as it judges every residue row, so a row whose pin is removed goes at the
next turn, as the cascade deletes a row once nothing freezes it. Of the keys a decision
move wrote `deleted` (`moved`), the pass judges only those a mark names, which only a move
of this build writes: a move of an earlier build, or of a build N-1 replica, took the
source's name alone, judged nothing in its shadow and deleted the `kept` edge that recorded
a restore, so a row a person restored there reads as one no one stands behind. The rows
such a move left stay. Every other purge of this build takes both names, so no residue key
calls for a retire.

Each residue key is judged as the cascade judges a decision's row in the shadow, over the
head read at the version the page read (a head at another version, written since or not in
the history yet, holds the key for the next walk). Where that head is a move's tombstone
(`labels.left_by_a_move`) and the namespace's name holds a row with its memory id, that
row is judged in place of the tombstone: one that is not tombstoned lives on there, its
author read from the shadow first, where its versions before the move are, and a
tombstoned one is not served and goes; where the name holds none, a purge took the memory
there after the move, and the tombstone is judged as a delete's. A served row a person or
a process stands behind (`decision_lineage.frozen_by`, or a restore its purge marked)
stays, unless a provider's terms or the orphaned purge took the decision, and under a
privacy cause its history loses the texts the extractor wrote, in the shadow and, for a
row living on, under the namespace's name too, its own text kept as decided and as
proposed; a served row whose author is not read waits, since the frozen rule is never
guessed; any other row, a tombstone a delete left or history alone, is purged there with
every version and copy (`decision_purge.purge_other_name`), and a row living on under the
namespace's name with the key's rows under both names (`decision_purge.purge_keys`), over
the version of the row the pass judged, so a write since leaves the key for a later pass.
Under a provider's terms the rows derived from the decision go first, and a key whose
derived rows are not all gone waits (both `decision_cascade_acts.settle_in_shadow`).

A purge under the erasure cause that took the namespace's name alone (the speaker saga's,
a speaker erasure's release or mining of a held document, or the cascade's after an
erasure removed a document) deleted every edge of the key and wrote no address-less row,
so its residue is a key with no edge at all, as a decision whose edges the cascade dropped
with no privacy cause, which stays. Of the page's keys with no edge, settled, the pass
reads three records of such a purge (`recorded_by_erasures`). A completed speaker erasure's
`decision` item, whose saga purged every version and copy, frozen ones included, takes the
key whole while its newest version there is at or before the later of the start of the
erasure's decisions step and the item's record in ClickHouse, since the saga purges a key
after it records it. Under the Postgres authority the step's start alone bounds the
versions taken whole, and the item's record those judged as a privacy cause's, since an
earlier build stamped an item it wrote back from Postgres at that read. A speaker erasure's
wait row for a held document that names the key, while that version is at or before the
row's newest write, and the cascade's `decision.cascade` audit of its purge under the
erasure cause naming the memory id of the key's newest version there, while that version is
at or before the audit's time, judge the key as any residue key of a privacy cause, a
served row with a version a person wrote reading as restored: the restore's record went
with the edges, and a wait row's newest write may follow its last purge. A key written
since, or with no record, is left. No row living on under the namespace's name is taken
whole (`_judge`), and one a person wrote a version of there reads as restored, since a
namespace's restore of a snapshot taken before the purge brings the memory back with its id
(`_brought_back`). Where the turn keeps such a row of a key the saga took whole, the key's
history in the shadow loses every text up to the move's tombstone the page read, that row's
own too, in place: its rows stay, so the key stays on the shadow's pages and is judged at
each walk, and it goes with that row once nothing keeps the row, while the saga's record
lasts. A process keeps, with its turns in a namespace, the start of its last whole walk
through the shadow's pages and the memory ids the audit named (`AuditMark`), so after its
first walk a key's read of the audit starts a day before that walk did; an audit row
readable more than a day after its time is found only by a process that had not walked the
shadow. A record has limits: a saga's lives as long as the erasure's ledger row, about 90
days after the request, a wait row 90 days after its release, and an audit write fails open
and the audit's retention drops rows; past its record a key is left, a row kept under the
namespace's name and its rows in the shadow, their texts redacted, included.

Each row whose head the purge took is audited `deleted` (`decision.cascade`, reason
`source_removed:<cause>`), carrying the label of the row as the pass read it, and counted
in the pass's `deleted`; a subject names no document, since a `deleted` edge keeps no
address. The edges read `deleted` already, or are gone; where an erasure is among the
causes they recorded, once the key's rows are gone from both names the pass deletes its
lineage links (a purge under the shadow's name deletes none) and then the `deleted` edges
it reads, each at the version read (`decision_purge.erase_edges`), or the confirm of a
purge of both names under an erasure cause deletes every edge, as an erasure that took
both names leaves neither. The audit records the row's deletion, which stands whatever
becomes of the edges. Where the delete of the links or of the edges fails once the rows
are gone, the edges stay marked, so each page also reads the keys of its range whose edges
an erasure's keep marked, with the memory id of the row it kept
(`decision_sources.erasure_marks`): one with no version in the shadow loses its links and
edges at that turn once its rows, read under both names, tombstones included, are gone
from both, since a row can stand in the shadow with no history (the retention window
removed it, or a replica that trails holds the row alone). Under any other cause, the
links a lineage event sent since the keep stay where the row goes in the shadow, or where
their delete fails once both names are clean: they name the decision's address alone, no
document and no text.
"""

from __future__ import annotations

import logging
import time
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal, NamedTuple

from server.core import audit_label, pg
from server.core.ch import decision_reads, sequential_reads
from server.core.datetimes import utc_now
from server.core.naming import shadow_of
from server.erasure.app import ledger_reads
from server.knowledge.domain.removals import PRIVACY_CAUSES, TERMS_CAUSES
from server.memory.app import (
    decision_cascade_acts,
    decision_lineage,
    decision_lineage_links,
    decision_purge,
    past_time,
)
from server.memory.domain.labels import left_by_a_move
from server.memory.domain.lineage import (
    CASCADE_ACTOR,
    ERASURE_CAUSE,
    EXTRACTOR_ACTORS,
    EXTRACTOR_WRITER,
    MOVED_CAUSE,
    ORPHANED_CAUSE,
    RESTORED,
    MemoryKey,
)
from server.memory.domain.provenance import pipeline_actor
from server.memory.store import MemoryRow, memory_rows_by_identity_keys
from server.memory.store import decision_sources as store
from server.memory.store.decision_purge import GROUP_KEYS
from server.memory.store.decision_sources import ShadowKey
from server.memory.store.rows import IdentityKey
from server.observability import audit, metrics
from server.workers import pass_context

log = logging.getLogger(__name__)

# not a setting: the shadow's keys one pass reads in a namespace
PAGE_KEYS: Final = 2000
# not a setting: how old a row's newest version is before the pass judges it; the
# extractor writes a row, then its edges (`decision_lineage.record_mined`)
SETTLE_NS: Final = 3600 * 10**9
# not a setting: how far before the start of the last whole walk through a shadow's pages
# the next walk's reads of the audit start: an audit row is readable a little after its
# time (an insert's flush, a replica's lag, another replica's clock)
AUDIT_MARGIN_NS: Final = 86400 * 10**9


@dataclass(slots=True)
class AuditMark:
    """What a process read of the cascade's erasure audit in one namespace's shadow, kept
    with its turns there (`decision_cascade._Seen`): when its last whole walk through the
    shadow's pages started (`since`, nanoseconds, 0 before one), when the walk under way
    started, and the memory ids the audit named, with the audit's time, in the last whole
    walk (`named`) and in the walk under way (`naming`). A walk's reads each see the audit
    rows written before it started, so the next walk's read of a key starts
    `AUDIT_MARGIN_NS` before that; an id the audit named is not read again, and one the
    walks stop meeting is dropped with its walk's set."""

    since: int = 0
    started: int = 0
    named: dict[str, int] = field(default_factory=dict)
    naming: dict[str, int] = field(default_factory=dict)

    def begin(self, now: int) -> None:
        """A walk starts at the shadow's first page."""
        self.started, self.naming = now, {}

    def walked(self) -> None:
        """The walk read the shadow's last page: every key of the shadow was read after it
        started."""
        self.since, self.named = self.started, self.naming


class Residue(NamedTuple):
    """The cause of the purge whose confirm left a key's rows in the shadow, and four
    flags. `restored`: a purge of the key kept its row there for a person's restore, which
    a `kept_by` edge says and the row itself cannot show, or, for a key an erasure's record
    judges as a privacy cause's (a wait row, the cascade's audit, a saga's item past the
    versions it took whole), a version a person wrote there shows, or, for such a key of
    `here`, one a person wrote under the namespace's name (`_brought_back`). `erased`: an
    erasure is among the causes its edges recorded, so its edges go once no row of the key
    is left under either name. `whole`: a completed speaker erasure recorded the key for
    its purge, which takes every version and copy, frozen ones included. `recorded`: an
    erasure's record found the key, which holds no edge, so it is not `erased`."""

    cause: str
    restored: bool
    erased: bool
    whole: bool = False
    recorded: bool = False


class Swept(NamedTuple):
    """One namespace's turn: where the next starts ('' from the first key), whether its page
    was cut at its bound, whether a key of it is left (a purge not confirmed or put off, a
    redaction or derived rows left), and how many keys it held for the next walk (`_Holds`).
    A key left on a page that was not cut, the shadow's last, reads that page again at the
    next turn; a key held does not: it stays on the shadow's pages, and the next walk reads
    it again."""

    after: str
    cut: bool
    left: bool
    waiting: int = 0

    @property
    def behind(self) -> bool:
        """Whether the next turn is owed at the next pass."""
        return self.cut or self.left


class _Read(NamedTuple):
    """A turn's page: the shadow's keys of it, the keys an erasure's keep marked that hold
    no version there, each with the memory id of the row that keep kept
    (`store.erasure_marks`), whether the page was cut at its bound, and where the next
    starts ('' from the first key)."""

    shadow: list[ShadowKey]
    marked: dict[str, str]
    cut: bool
    following: str


@dataclass(slots=True)
class _Page:
    """A page's residue keys as the turn judged them: the purge's cause of each, the row
    judged of each that has one (its head in the shadow at the version the page read, or for
    a key of `here`, its row under the namespace's name), those the turn takes, and those it
    keeps under a privacy cause. `here`: the keys whose memory a move stored under the
    namespace's name, whose row there holds the tombstone's memory id, and lives on there
    unless it is tombstoned (`_living_on`). `erased`: the keys whose edges recorded an
    erasure among their causes (`Residue.erased`). `whole`: the keys of `here` a speaker
    erasure took whole whose row under the namespace's name the turn keeps, whose history in
    the shadow loses every text up to `held_there`, that row's own too. `held_there`: the
    version of the head in the shadow of each key of `here` (the move's tombstone), at which
    the purge of both names finds it."""

    causes: Mapping[str, str]
    heads: Mapping[str, MemoryRow]
    here: frozenset[str]
    erased: frozenset[str]
    held_there: Mapping[str, int] = field(default_factory=dict)
    taken: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    whole: set[str] = field(default_factory=set)


@dataclass(slots=True)
class _Holds:
    """The keys a turn holds for the next walk, by why: `behind`, those whose head in the
    shadow or history under the namespace's name is at another version than the page read
    (a write since the read, or under the Postgres authority one whose delivery to
    ClickHouse is owed or parked); `settling`, those whose row under the namespace's name
    was written within `SETTLE_NS` of the read; `unpublished`, those the turn's wait for
    publication left unread (`_Publication`). A held key stays on the shadow's pages and
    holds no walk: the next walk reads it again."""

    behind: set[str] = field(default_factory=set)
    settling: set[str] = field(default_factory=set)
    unpublished: set[str] = field(default_factory=set)

    @property
    def keys(self) -> set[str]:
        """Every key held."""
        return self.behind | self.settling | self.unpublished

    def counted(self, org: str, namespace: str) -> int:
        """How many keys the turn holds, logged with the namespace by why, one line a turn
        where it holds one."""
        held = self.keys
        if held:
            log.info(
                "decision residue: %s/%s holds keys for the next walk: %d at another version"
                " than the page read, %d written within the settle window, %d left unread"
                " by a refused wait",
                org,
                namespace,
                len(self.behind),
                len(self.settling),
                len(self.unpublished),
            )
        return len(held)


class _Brought(NamedTuple):
    """What `_brought_back` read of the keys it was asked: those that read as restored,
    those whose history under the namespace's name lacks the row's version, and those the
    wait for publication left unread."""

    restored: set[str]
    behind: set[str]
    unpublished: set[str]


@dataclass(slots=True)
class _Publication:
    """A turn's wait for ClickHouse to hold what the Postgres authority committed under
    the namespace's name and its derived shadow (`_published`), made at most once, before
    the turn reads a history there a person's version keeps a row by."""

    org: str
    namespace: str
    done: bool | None = None

    async def published(self) -> bool:
        """Whether the wait passed, waited for at the first call alone."""
        if self.done is None:
            self.done = await _published(self.org, self.namespace)
        return self.done


def _ident(org: str, namespace: str, key: str) -> IdentityKey:
    """The extractor's row at `key` under `namespace`: what the reads under the key's
    other name take (`decision_purge.rows_under_other_name`)."""
    return (org, namespace, *EXTRACTOR_WRITER, key)


def residue_cause(found: ShadowKey, settled_before: int) -> Residue | None:
    """The cause of the purge whose confirm left `found`'s rows in the shadow, with
    whether a purge of the key marked a restore (`kept_by`), or None where they are not
    its residue: a key with an edge that is not `deleted` (the cascade judges its row
    there), one no `deleted` edge of which names the memory id of its newest version
    (another incarnation's), one a decision move wrote `deleted` with no mark (a move of
    an earlier build or of a build N-1 replica, which kept no record of a restore), and
    one whose newest version is at or after `settled_before` (nanoseconds, the writer's
    clock). Of several causes, a provider's terms first, then the first by name; an
    erasure among them is named apart (`Residue.erased`)."""
    if found.standing_edges or found.version >= settled_before:
        return None
    own = [(cause, kept) for memory_id, cause, kept in found.purges if memory_id == found.memory_id]
    causes = sorted({cause for cause, _kept in own})
    restored = any(kept == RESTORED for _cause, kept in own)
    if not causes or (MOVED_CAUSE in causes and not any(kept for _cause, kept in own)):
        return None
    cause = next((c for c in causes if c in TERMS_CAUSES), causes[0])
    return Residue(cause, restored, ERASURE_CAUSE in causes)


def _judged(
    row: MemoryRow | None, residue: Residue, author: str | None
) -> Literal["take", "keep", "wait"]:
    """What the pass does to a residue key whose row judged is `row` (its head in the
    shadow, or its row under the namespace's name where the memory lives on), as the
    cascade judges a served row (`lineage.decide`, R7-R9): a served row a person or a
    process stands behind, or one whose purge marked a restore (no author read), stays;
    one whose author was not read waits; neither holds when a provider's terms or the
    orphaned purge took the decision (no one stands behind a row then), or a speaker
    erasure's purge that takes it whole. Every other row goes, a restored one the person
    since deleted or rejected too."""
    if row is None or not decision_lineage.served(row):
        return "take"
    if residue.whole or residue.cause in TERMS_CAUSES or residue.cause == ORPHANED_CAUSE:
        return "take"
    if residue.restored:
        return "keep"
    if author is None:
        return "wait"
    return "keep" if decision_lineage.frozen_by(row, None, content_author=author) else "take"


async def sweep(
    org: str,
    namespace: str,
    *,
    after: str,
    audit_mark: AuditMark,
    pass_id: str,
    counts: Counter[str],
) -> Swept:
    """One page of `namespace`'s shadow from `after` (`_read`): the lineage links and the
    edges of the keys an erasure's keep marked whose rows are gone from both names, read
    under both names, deleted (`_erase_left`), then the page's residue keys judged
    (`_judge`) and acted on (`_act`). The first page starts a walk through the shadow in
    `audit_mark`, and the last ends it, once the erasure's records of its keys are read.
    Nothing is sent while the mutation tables are behind
    (`decision_purge.mutations_behind`). The keys held for the next walk (`_Holds`) are
    counted and logged once a turn, and do not hold this one."""
    if not after:
        audit_mark.begin(time.time_ns())
    read = await _read(org, namespace, after)
    settled = time.time_ns() - SETTLE_NS
    publication, holds = _Publication(org, namespace), _Holds()
    residues = {
        k.memory_key: r for k in read.shadow if (r := residue_cause(k, settled)) is not None
    }
    residues |= await recorded_by_erasures(
        org,
        namespace,
        [k for k in read.shadow if not k.purges and not k.standing_edges and k.version < settled],
        audit_mark,
        publication,
        holds,
    )
    following, cut, left = read.following, read.cut, False
    if not cut:
        audit_mark.walked()
    if residues or read.marked:
        if await decision_purge.mutations_behind():
            following, cut, left = after, False, True
        else:
            left = await _erase_left(org, namespace, read.marked)
            if residues:
                versions = {k.memory_key: k.version for k in read.shadow}
                judged = await _judge(
                    org, namespace, residues, versions, settled, publication, holds
                )
                left |= await _act(org, namespace, judged, pass_id, counts)
            following = after if left and not cut else following
    return Swept(following, cut, left, holds.counted(org, namespace))


async def _act(org: str, namespace: str, judged: _Page, pass_id: str, counts: Counter[str]) -> bool:
    """The page's keys as the turn judged them acted on: the history of each kept under a
    privacy cause redacted, each key of `_Page.whole` through the version of its head in the
    shadow the page read, and the rows derived from each taken under a provider's terms
    purged (`decision_cascade_acts.settle_in_shadow`), then the taken keys ready purged
    there, a group of at most `GROUP_KEYS` keys at a time, and audited (`_purge`). Answers
    whether a key is left."""
    prepared = await decision_cascade_acts.settle_in_shadow(
        org=org,
        namespace=namespace,
        pass_id=pass_id,
        rows=judged.heads,
        kept=judged.kept,
        taken={k: judged.causes[k] for k in judged.taken},
        counts=counts,
        here=judged.here,
        whole={k: judged.held_there[k] for k in judged.whole},
    )
    left = prepared.left
    for group in _groups(prepared.ready, judged):
        pass_context.check_stop()
        left |= await _purge(org, namespace, group, judged, pass_id, counts)
    return left


async def _read(org: str, namespace: str, after: str) -> _Read:
    """The page from `after`: the shadow's keys (`store.shadow_keys`), then over the same
    keys the edges under the namespace an erasure's keep marked (`store.erasure_marks`),
    at most `PAGE_KEYS` of each. The page ends where the first of the two reads that
    filled its bound ends, so each holds every key up to there, and a marked key that is
    not among the shadow's holds no version there."""
    shadow = await store.shadow_keys(org, namespace, PAGE_KEYS, after=after)
    upto = shadow[-1].memory_key if len(shadow) >= PAGE_KEYS else None
    marked = await store.erasure_marks(org, namespace, PAGE_KEYS, after=after, upto=upto)
    if len(marked) >= PAGE_KEYS:
        upto = list(marked)[-1]
        shadow = [k for k in shadow if k.memory_key <= upto]
    names = {k.memory_key for k in shadow}
    left = {k: memory_id for k, memory_id in marked.items() if k not in names}
    return _Read(shadow, left, upto is not None, upto or "")


async def _erase_left(org: str, namespace: str, marked: Mapping[str, str]) -> bool:
    """The lineage links and the edges of the marked keys (memory_key → the memory id of
    the row an erasure's keep kept in the shadow) that hold no row under either name
    deleted (`_erase`), a group of at most `GROUP_KEYS` keys at a time: that erasure wrote
    the edges `deleted`, and the turn that took the row, or its purge of both names,
    failed to delete the links or the edges once the rows were gone. The rows are read
    under both names, tombstones included, at sequential consistency, since the history
    the page reads does not tell: a key whose row stands under either name (in the shadow
    one whose history the retention window removed, or that a replica holds and not its
    history yet) keeps its edges, and the page's next reading finds it again. Whether a
    key is left."""
    if not marked:
        return False
    keys = list(marked)
    there = await decision_purge.rows_under_other_name([_ident(org, namespace, k) for k in keys])
    held = {ident[5] for ident in there} | set(await _heads_here(org, namespace, keys))
    gone = [k for k in keys if k not in held]
    left = False
    for start in range(0, len(gone), GROUP_KEYS):
        pass_context.check_stop()
        group = gone[start : start + GROUP_KEYS]
        ids = {k: marked[k] for k in group}
        left |= len(await _erase(org, namespace, group, ids)) < len(group)
    return left


async def recorded_by_erasures(
    org: str,
    namespace: str,
    bare: Sequence[ShadowKey],
    audit_mark: AuditMark,
    publication: _Publication,
    holds: _Holds,
) -> dict[str, Residue]:
    """The keys of `bare` (keys of the shadow with no edge under `namespace`, settled) whose
    rows a purge under the erasure cause left there, by its record, each with that cause.
    First those a completed speaker erasure recorded for its purge
    (`ledger_reads.decisions_erased`): taken whole while the newest version there is at or
    before the later of the erasure's decisions step's start and the item's record (the
    start alone under the Postgres authority), since the saga purges a key after it
    records it, and under the Postgres authority judged as a privacy cause's while it is
    at or before the item's record. Then those a speaker erasure's wait row for a held
    document names (`ledger_reads.decisions_released`), while that version is at or before
    the row's newest write, and those whose memory id the cascade audited deleted under
    that cause (`_audited`), while it is at or before the audit's time. All but those
    taken whole are judged as residue keys of a privacy cause, marked restored when a
    person wrote a version of them there (`store.written_by_people`): the record of a
    restore went with the edges, and a wait row's newest write, or an item an earlier
    build wrote back from Postgres, may follow the purge. That history is read once the
    turn's wait for publication passed (`publication`): under the Postgres authority a
    version reaches it once its commit is published, in no fixed order, so a person's
    version whose delivery is parked could be missing while a later one is there. Keys the
    wait leaves unread are held for the next walk (`holds`). None is marked
    `Residue.erased`: the purge left no edge of the key, so an edge it holds once the pass
    takes its rows is a later mining's, which no erasure asked to delete."""
    if not bare:
        return {}
    found: dict[str, Residue] = {}
    judged: set[str] = set()
    versions = {k.memory_key: k.version for k in bare}
    recorded = await ledger_reads.decisions_erased(org, namespace, list(versions))
    for key, bound in recorded.items():
        if versions[key] <= bound.whole:
            found[key] = Residue(
                ERASURE_CAUSE, restored=False, erased=False, whole=True, recorded=True
            )
        elif versions[key] <= bound.judged:
            judged.add(key)
    rest = [k for k in bare if k.memory_key not in found and k.memory_key not in judged]
    if rest:
        released = await ledger_reads.decisions_released(
            org, namespace, [k.memory_key for k in rest]
        )
        judged |= {k.memory_key for k in rest if k.version <= released.get(k.memory_key, -1)}
    ask = [k for k in rest if k.memory_key not in judged]
    audited = await _audited(org, namespace, ask, audit_mark) if ask else set()
    hits = [k.memory_key for k in bare if k.memory_key in judged]
    hits += [k.memory_key for k in ask if k.memory_id in audited]
    if hits and not await publication.published():
        holds.unpublished.update(hits)
        return found
    people = await store.written_by_people(org, namespace, hits) if hits else set()
    return found | {
        k: Residue(ERASURE_CAUSE, restored=k in people, erased=False, recorded=True) for k in hits
    }


async def _audited(
    org: str, namespace: str, keys: Sequence[ShadowKey], audit_mark: AuditMark
) -> set[str]:
    """The memory ids of `keys` the cascade's audit names deleted under the erasure cause
    at or after the newest version of their key (`store.erasure_purges_audited`). The
    audit is appended at each row's time and never rewritten, so an id the walks' mark
    (`audit_mark`) holds named is not read again, and another key's read starts at its
    version or `AUDIT_MARGIN_NS` before the last whole walk started, the later: a walk's
    first read reaches the oldest candidate's version, and each after it the rows written
    since the walk before, and a day more."""
    hits: set[str] = set()
    ask: list[ShadowKey] = []
    for k in keys:
        at = audit_mark.naming.get(k.memory_id) or audit_mark.named.get(k.memory_id, 0)
        if at >= k.version:
            hits.add(k.memory_id)
            audit_mark.naming[k.memory_id] = at
        else:
            ask.append(k)
    if not ask:
        return hits
    floor = audit_mark.since - AUDIT_MARGIN_NS
    read = await store.erasure_purges_audited(
        org, namespace, {k.memory_id for k in ask}, min(max(k.version, floor) for k in ask)
    )
    for k in ask:
        at = read.get(k.memory_id, 0)
        if at >= k.version:
            hits.add(k.memory_id)
            audit_mark.naming[k.memory_id] = at
    return hits


async def _erase(
    org: str, namespace: str, names: list[str], ids: Mapping[str, str], *, links: bool = True
) -> set[str]:
    """For the keys `names` of an erasure's keep, whose rows are gone from both names:
    with `links`, their lineage links deleted under the review lease of the row that keep
    kept (`ids`, a key it leaves out under none; `decision_lineage_links.erase_purged`),
    then the `deleted` edges of those whose links went (`decision_purge.erase_edges`), as
    an erasure that took both names leaves neither. A key whose links or edges are left
    keeps its marked edges for a later turn (`_erase_left`). Answers the keys done."""
    if links:
        with pipeline_actor(CASCADE_ACTOR):
            names = await decision_lineage_links.erase_purged(org, namespace, names, ids)
    keys = [(namespace, *EXTRACTOR_WRITER, k) for k in names]
    return {k[4] for k in await decision_purge.erase_edges(org, keys)}


def _groups(ready: list[str], page: _Page) -> list[list[str]]:
    """The keys ready to go in groups of at most `GROUP_KEYS`: those whose rows are in the
    shadow alone, then those living on under the namespace's name by the purge's cause,
    since one purge of both names takes one cause."""
    there = [k for k in ready if k not in page.here]
    runs = [there] + [
        [k for k in ready if k in page.here and page.causes[k] == cause]
        for cause in sorted({page.causes[k] for k in ready if k in page.here})
    ]
    return [run[i : i + GROUP_KEYS] for run in runs for i in range(0, len(run), GROUP_KEYS)]


async def _judge(
    org: str,
    namespace: str,
    residues: Mapping[str, Residue],
    versions: Mapping[str, int],
    settled: int,
    publication: _Publication,
    holds: _Holds,
) -> _Page:
    """The residue keys' heads in the shadow, read once, and the authors of the served rows
    judged whose purge marked no restore and that no speaker erasure takes whole
    (`_authors`), each key judged (`_judged`) over a head at the version the page read, or
    none. A head at another version (a write since the page's read, or one whose history
    has not reached `loom.memory_versions` yet, such as a write under the Postgres
    authority whose delivery is parked) holds its key for the next walk (`holds`), as a key
    of `here` whose history lacks its row's version does (`_brought_back`), and the walk
    moves on. A key whose head there is a move's tombstone is judged by its row under the
    namespace's name where the memory lives on there (`_living_on`), and otherwise as a
    tombstone a delete left; a row there at or after `settled` (nanoseconds, `SETTLE_NS`
    before the page's read) holds its key for the next walk too, as a key of the shadow
    that new is not residue: a mining writes its row before its edge, which the page may
    not have read. A speaker erasure takes no such row whole: its saga's purge took every
    version under that name, so the row there was written since, and it is judged as a
    privacy cause's. Such a row of a key an erasure's record found reads as restored where
    a person wrote it or a version of it there (`_brought_back`), and its key is held for
    the next walk while that history cannot be read whole. The key's rows in the shadow,
    which that purge asked for, go with it, and where the turn keeps it, lose every text up
    to the move's tombstone the page read, its own too (`_Page.whole`): a purge of them
    alone would leave the pass no key to judge that row by once nothing keeps it."""
    idents = {k: _ident(org, namespace, k) for k in residues}
    read = await decision_purge.rows_under_other_name(list(idents.values()))
    there = {k: read[i] for k, i in idents.items() if i in read}
    rewritten = {k for k, row in there.items() if int(row.version) != versions[k]}
    there = {k: row for k, row in there.items() if k not in rewritten}
    here = await _living_on(
        org, namespace, {k: row for k, row in there.items() if left_by_a_move(row)}
    )
    holds.settling |= {k for k, row in here.items() if int(row.version) >= settled}
    brought = await _brought_back(
        org,
        namespace,
        {k: row for k, row in here.items() if k not in holds.settling},
        residues,
        publication,
    )
    holds.behind |= rewritten | brought.behind
    holds.unpublished |= brought.unpublished
    waiting = holds.keys
    heads = there | here
    whole_here = {k for k in here if residues[k].whole}
    residues = {
        k: r._replace(whole=False, restored=r.restored or k in brought.restored) if k in here else r
        for k, r in residues.items()
    }
    served = {
        k: row
        for k, row in heads.items()
        if k not in waiting
        and decision_lineage.served(row)
        and not residues[k].restored
        and not residues[k].whole
    }
    authors = await _authors(org, namespace, served, here)
    page = _Page(
        {k: r.cause for k, r in residues.items()},
        heads,
        frozenset(here),
        frozenset(k for k, r in residues.items() if r.erased),
        held_there={k: int(there[k].version) for k in here},
    )
    for k, residue in residues.items():
        if k in waiting:
            continue
        act = _judged(heads.get(k), residue, authors.get(k))
        if act == "take":
            page.taken.append(k)
        elif act == "keep" and residue.cause in PRIVACY_CAUSES:
            page.kept.append(k)
        if act == "keep" and k in whole_here:
            page.whole.add(k)
    return page


async def _brought_back(
    org: str,
    namespace: str,
    here: Mapping[str, MemoryRow],
    residues: Mapping[str, Residue],
    publication: _Publication,
) -> _Brought:
    """The keys of `here` an erasure's record found (`Residue.recorded`) whose row there a
    person wrote, or whose history under the namespace's name holds a version a person
    wrote (`store.by_a_person`, `store.histories_here`), which read as restored: the purge
    took every version under that name, so the row there was written since, and a
    namespace's restore of a snapshot taken before the purge brings the memory back with
    its id, under the restoring person's name. A move's version there names the last writer
    before the move, a pinner among them, so such a row reads as restored too: the pass
    keeps more than it must rather than purge a row a person brought back. The history is
    read at sequential consistency, as the row is under ClickHouse, and once the turn's
    wait for publication passed (`publication`): under the Postgres authority the row is
    read from Postgres and a version reaches ClickHouse's history once its commit is
    published, in no fixed order. Answers the keys brought back, those the wait left unread
    and the other keys asked whose history there lacks the row's version, both for the
    caller to hold, but for a row whose versions the memory retention window removed
    (`_aged_out`): one the extractor wrote is judged by what is left, and one another
    writer wrote reads as restored, since a restore's versions carry the snapshot's
    `created_at`, which the versions written over them keep, so the window can remove a
    person's restore with them."""
    asked = {k: row for k, row in here.items() if residues[k].recorded and not residues[k].restored}
    brought = {k for k, row in asked.items() if store.by_a_person(row.actor)}
    rest = [k for k in asked if k not in brought]
    if not rest:
        return _Brought(brought, set(), set())
    if not await publication.published():
        return _Brought(brought, set(), set(rest))
    history = await store.histories_here(org, namespace, rest)
    brought |= {k for k in rest if k in history and history[k].people}
    missing = {
        k: asked[k]
        for k in rest
        if k not in brought and (k not in history or history[k].newest < int(asked[k].version))
    }
    aged = await _aged_out(org, namespace, missing) if missing else set()
    brought |= {k for k in aged if missing[k].actor not in EXTRACTOR_ACTORS}
    return _Brought(brought, set(missing) - aged, set())


async def _aged_out(org: str, namespace: str, rows: Mapping[str, MemoryRow]) -> set[str]:
    """The keys of `rows` (rows under the namespace's name) whose versions there the memory
    retention window removed, while the row's own expiry keeps it: the window takes a
    key's versions by the `created_at` of its life (`past_time.aged_out`), so its history
    holds none of them. None where no window applies, as under the Postgres authority. The
    window decides whether the row is judged, so it is read as a decision read."""
    with decision_reads():
        days = await past_time.window_days(org, namespace)
    if days is None:
        return set()
    window, now = past_time.Window(days, may_have_removed=True), utc_now()
    return {k for k, row in rows.items() if past_time.aged_out(row.created_at, window, now)}


async def _published(org: str, namespace: str) -> bool:
    """Whether ClickHouse holds every memory row committed under the namespace's name and
    its derived shadow so far: under the Postgres authority, after the wait at their
    delivery barrier (`pg_validation.admit_review_rows`), for every revision, as a pass
    with no caller takes it. A person's version whose commit is not published while a
    later one is would read as missing from a history there, and the row as no person's.
    A delivery owed past the wait, a parked one, or an authority that does not answer
    answers False, logged with the namespace: the keys the turn would read that history
    for are held, and nothing of them is purged. True under ClickHouse alone."""
    if not pg.enabled():
        return True
    from server.memory.app.search import pg_validation

    try:
        # Every revision, whatever a caller reads: the pass has none, and a version a
        # person wrote keeps the row.
        await pg_validation.admit_review_rows(org, [namespace, shadow_of(namespace)])
    except pg_validation.UNPUBLISHED_ERRORS as e:
        log.info("decision residue: %s/%s waits for publication: %s", org, namespace, e.code)
        return False
    return True


async def _authors(
    org: str, namespace: str, served: Mapping[str, MemoryRow], here: Collection[str]
) -> dict[str, str]:
    """memory_key → the author of each served row's content
    (`decision_lineage.content_authors_of`): for a row in the shadow, read under the
    namespace's name first, and for a row of `here`, under the shadow first, where its
    versions before the move are. The move's own version under the namespace's name names
    the last writer before the move (a pinner, a copier) and is read only for a text first
    written there. At sequential consistency: under the Postgres authority the turn's wait
    can publish a person's older version just before (`_published`), which a replica that
    trails would leave out. What it answers decides whether a row is kept, so it is a
    decision read."""
    there = [row for k, row in served.items() if k not in here]
    moved = [row for k, row in served.items() if k in here]
    authors: dict[str, str] = {}
    with sequential_reads(), decision_reads():
        if there:
            authors |= await decision_lineage.content_authors_of(org, namespace, there)
        if moved:
            authors |= await decision_lineage.content_authors_of(org, shadow_of(namespace), moved)
    return authors


async def _living_on(
    org: str, namespace: str, moves: Mapping[str, MemoryRow]
) -> dict[str, MemoryRow]:
    """The newest row under the namespace's name of each key of `moves` (whose head in the
    shadow is a move's tombstone, `labels.left_by_a_move`) that holds that tombstone's
    memory id: a keyed write, a copy, a restore or a declassify stored the memory there,
    where it lives on, and the pass judges that row in place of the tombstone. A row there
    that is tombstoned is not served, so its key goes, with its rows under both names. A
    key whose name holds no such row was purged there after the move, and its tombstone in
    the shadow is a delete's."""
    found = await _heads_here(org, namespace, list(moves))
    return {k: row for k, row in found.items() if str(row.memory_id) == str(moves[k].memory_id)}


async def _heads_here(org: str, namespace: str, keys: list[str]) -> dict[str, MemoryRow]:
    """Each key's newest row under the namespace's name, tombstoned or not, in one
    statement. What it answers decides what the pass takes, so it is a decision read."""
    if not keys:
        return {}
    idents = {_ident(org, namespace, k): k for k in keys}
    with decision_reads():
        found = await memory_rows_by_identity_keys(
            list(idents), sequential=True, include_tombstoned=True
        )
    return {idents[i]: row for i, row in found.items()}


async def _purge(
    org: str, namespace: str, group: list[str], page: _Page, pass_id: str, counts: Counter[str]
) -> bool:
    """One group purged over the rows the pass judged, then audited, whether or not the
    purge returned: whether a key of it is left (a head written since, its rows not all
    gone yet). A key whose head moved since is not confirmed: the purge under the shadow's
    name runs the group without it (`decision_purge.purge_other_name`'s `held_at`), and
    for one of both names, which raises HeadsMoved, the group runs again without it."""
    left = False
    try:
        while group:
            try:
                with pipeline_actor(CASCADE_ACTOR):
                    confirmed = await _take(org, namespace, group, page, pass_id)
            except decision_purge.HeadsMoved as e:
                left = True
                group = [k for k in group if k not in e.keys]
                continue
            left |= len(confirmed) < len(group)
            break
    finally:
        await _audit_taken(
            org, namespace, [k for k in group if k in page.heads], page, pass_id, counts
        )
    return left


async def _take(
    org: str, namespace: str, group: list[str], page: _Page, pass_id: str
) -> list[MemoryKey]:
    """The purge of one group over the version of each row the pass judged (`held_at`):
    under the shadow's name alone (`decision_purge.purge_other_name`), or for keys living
    on under the namespace's name, of the decision under both names with the purge's cause
    (`decision_purge.purge_keys`), over the version of the head in the shadow too
    (`held_there`: a write there since the read leaves its key unconfirmed, for a later
    turn to judge), which deletes the keys' lineage links, and whose confirm finds every
    edge `deleted` already, or under an erasure cause deletes them; then, for the keys of
    `page.erased`, what the purge did not delete of their links and edges (`_erased`).
    Answers the keys confirmed."""
    keys = [(namespace, *EXTRACTOR_WRITER, k) for k in group]
    held = {k: int(page.heads[k].version) for k in group if k in page.heads}
    if group[0] not in page.here:
        gone = await decision_purge.purge_other_name(org, keys, vectors="now", held_at=held)
        return await _erased(org, namespace, gone, page, links=True)
    cause = page.causes[group[0]]
    gone = await decision_purge.purge_keys(
        org,
        keys,
        identity=EXTRACTOR_WRITER,
        lineage=True,
        cause=cause,
        pass_id=pass_id,
        vectors="now",
        held_at=held,
        both_names=True,
        held_there={k: page.held_there[k] for k in group if k in page.held_there},
    )
    if cause == ERASURE_CAUSE:
        return gone
    return await _erased(org, namespace, gone, page, links=False)


async def _erased(
    org: str, namespace: str, gone: list[MemoryKey], page: _Page, *, links: bool
) -> list[MemoryKey]:
    """`gone`, the keys whose rows the purge confirmed gone, less those of `page.erased`
    whose links (with `links`: a purge under the shadow's name deletes none) or `deleted`
    edges are left (`_erase`, under the review lease of the row the pass judged): an
    erasure that kept the row in the shadow wrote the edges `deleted`, and with both names
    clean an erasure leaves neither. A key left is found again by its marked edges
    (`_erase_left`)."""
    erased = [k[4] for k in gone if k[4] in page.erased]
    if not erased:
        return gone
    ids = {k: str(page.heads[k].memory_id) for k in erased if k in page.heads}
    done = await _erase(org, namespace, erased, ids, links=links)
    return [k for k in gone if k[4] in done or k[4] not in page.erased]


async def _audit_taken(
    org: str, namespace: str, headed: list[str], page: _Page, pass_id: str, counts: Counter[str]
) -> None:
    """Each key of `headed` (those whose row the pass judged) whose row is gone when read
    again under the name that held it, or for a key living on under the namespace's name,
    under neither name, audited `deleted` and counted in the pass's `deleted`: a row the
    purge left stays unaudited for the turn that takes it, so a key is audited once."""
    if not headed:
        return
    there = await decision_purge.rows_under_other_name([_ident(org, namespace, k) for k in headed])
    still = {ident[5] for ident in there}
    if headed[0] in page.here:
        still |= set(await _heads_here(org, namespace, headed))
    subjects = [
        _subject(org, namespace, page.heads[k], page.causes[k], pass_id)
        for k in headed
        if k not in still
    ]
    counts["deleted"] += len(subjects)
    metrics.record_decision_cascade("deleted", len(subjects))
    await audit.emit_many(
        "decision.cascade", org=org, namespace=namespace, actor=CASCADE_ACTOR, subjects=subjects
    )


def _subject(org: str, namespace: str, row: MemoryRow, cause: str, pass_id: str) -> dict[str, Any]:
    """The audit subject of a residue row the purge took: its memory id, the act and the
    purge's cause, carrying the row's label (`audit_label.label_of`), so only a reader of
    the row is served it. It names no document: a `deleted` edge keeps no address."""
    subject = {
        "memory_id": str(row.memory_id),
        "action": "deleted",
        "reason": f"source_removed:{cause}",
        "cause": cause,
        "pass_id": pass_id,
    }
    return audit_label.with_labels(org, namespace, subject, [audit_label.label_of(row)])
