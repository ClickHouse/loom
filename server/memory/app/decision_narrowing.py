"""A source's kept decisions split when the source stops being read by the whole collection,
as the sync worker. The rules are in docs/architecture/decision-lineage.md, Narrowing a
source.

`narrow` retires the source's unreviewed decisions and splits each kept decision its
documents support by its versions' live lineage; `preview` counts and lists what it would
split, from the same read. A split copies each part that leaves into the mirror first,
then changes the collection's side under the decision's review lease, with the decision
read again there and unchanged since the copies were made. A decision a run leaves
(`Narrowed.left`) keeps the source's edges, so a later run finds it again."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final, Literal, NamedTuple

from server.core import label_scope, leases, pg
from server.core.background import bounded_gather
from server.core.ch import decision_reads, get_client, own_write_reads
from server.core.datetimes import as_aware_utc, utc_now
from server.core.errors import OverloadedError, PreconditionFailedError
from server.core.hashing import served_content_sha256, served_row_value
from server.knowledge.domain.addresses import decision_address
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, mirror_uri
from server.memory.app import (
    decision_gates,
    decision_lineage_links,
    decision_moves,
    decision_purge,
    decision_rederive,
    decision_review,
    decision_versions_read,
)
from server.memory.app.decision import copy_version, kept_class
from server.memory.app.decision_lineage import served
from server.memory.app.decision_moves import Found, MoveCounts
from server.memory.app.decision_scope_keys import recorded_key
from server.memory.app.decision_versions_read import record_texts
from server.memory.app.decisions import parse_record_json
from server.memory.app.kind_records import ensure_kind_schema
from server.memory.app.provenance import acting_as, carried_pin
from server.memory.app.write import served_sha256
from server.memory.domain.decision_lineage_links import ScopeLink
from server.memory.domain.decision_removal import DocRef, moves_row, narrowing_plan
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.decision_scope import (
    Scope,
    after_key,
    disambiguated,
    item_scope,
    under_origin,
)
from server.memory.domain.decision_split import Part, SplitPlan, split
from server.memory.domain.decision_versions import (
    VersionRead,
    VersionStamp,
    active_version,
    oldest_first,
    stamp_of,
    tagged,
)
from server.memory.domain.labels import row_label, stored_label
from server.memory.domain.lineage import (
    EXTRACTOR_WRITER,
    SUPPORTING_STATES,
    LineageEdge,
    MemoryKey,
    extractor_key,
    own_edges,
    parse_citation,
)
from server.memory.domain.record_kinds import KINDS
from server.memory.domain.redaction_lineage import statement_hashes, versions_of_records
from server.memory.domain.trust import row_content_sha256
from server.memory.store import (
    MemoryRow,
    active_record,
    decision_sources,
    kind_records,
    memory_rows_by_identity_keys,
    pg_memory,
    records,
)
from server.memory.store import decision_moves as store
from server.memory.store import decision_purge as purge_store
from server.memory.store.decision_moves import CitedVersion
from server.memory.store.records import KindRecord

log = logging.getLogger(__name__)

# The cause a narrowing names on the versions it purges and the rows it queues.
CAUSE: Final = "narrowed"
# not a setting: how long a run's hold on its source outlives a holder that stopped
# renewing it; a live run renews it
LEASE_TTL_S: Final = 60.0
# The reasons a decision is left that no later run changes, since each waits for a
# person: a writer's own edit the split would lose, a copy's key the mirror holds
# otherwise, and a decision a person stands behind whose versions read none, the
# extractor holding no active record of it, which no run splits until one is written.
FINAL_REASONS: Final = frozenset({"edited", "refused", "unread"})
# Of those, the reasons the collection's own rows decide, its decision's versions and
# records, which an answer to a reader of the collection may name a decision by. What the
# mirror holds at the key a part's copy or the decision's move goes to decides `refused`
# (another decision's rows, records or blacklist there, or a write made there since):
# rows that reader may not be admitted to.
NAMED_REASONS: Final = frozenset({"edited", "unread"})
# The reason a decision is left while the key its part's copy goes to serves a row no
# record there states that the copy cannot take for its own (`_waits`), whose record may
# still land, or while a writer's own edit its split would lose sits beside a copy that
# only texts and times tell from a mined decision (`_told_apart`): a later run judges the
# key once a record or an edge there tells. A record there past the copy's, which no run
# removes, leaves the decision `refused` (`_copied`).
UNRECORDED: Final = "unrecorded"

Outcome = Literal["moved", "split", "none"]
# A decision's head version and review count, as its copies were made from it.
_Seen = tuple[int, int]


@dataclass(frozen=True, slots=True)
class Affected:
    """A kept decision a narrowing splits that has a version that moves or is stated
    again: its key, its scenario ('' for a sensitive one, whose text a list never shows),
    and the record ids of its versions that move, that stay and that are stated again from
    the collection's other sources. Listed only to a caller served every row of the
    collection (`preview`)."""

    memory_key: str
    scenario: str
    moving: tuple[str, ...]
    staying: tuple[str, ...]
    rederive: tuple[str, ...]


@dataclass(slots=True)
class Narrowed:
    """What a narrowing did with a source's decisions: the keys retired, moved whole into
    the mirror (under the key their part's list origin derives, `_keeper_key`), split, and
    the keys left with the reason; `unasked`, how many other sources' documents it took off
    a decision and left unasked to be mined again, those an ask did not reach
    (`decision_moves.mine_again`) and those of a decision whose purge was not confirmed
    (`_asks_skipped`); `running` when another run of the source held its lease, and
    `waiting` when not every live server reads a scoped decision key yet
    (`decision_gates.scope_ready`) while a decision holds an edge from the source's
    documents, so this run split nothing and each such decision waits for a later one."""

    retired: list[str] = field(default_factory=list)
    moved: list[str] = field(default_factory=list)
    split: list[str] = field(default_factory=list)
    left: dict[str, str] = field(default_factory=dict)
    unasked: int = 0
    running: bool = False
    waiting: bool = False

    @property
    def final(self) -> bool:
        """Whether this run left decisions, each for a reason no later run changes
        (`FINAL_REASONS`)."""
        return bool(self.left) and FINAL_REASONS.issuperset(self.left.values())

    @property
    def rerun_may_split(self) -> bool:
        """Whether this run left a decision a later run may split: one left for a reason a
        rerun changes, or every one while not every live server reads a scoped key."""
        return self.waiting or (bool(self.left) and not self.final)

    @property
    def settled(self) -> bool:
        """Whether this run left nothing for a later one: no decision left, for any
        reason, none waiting and no other run holding the lease."""
        return not (self.running or self.waiting or self.left)


@dataclass(frozen=True, slots=True)
class _Change:
    org: str
    collection: str
    mirror: str
    source_name: str
    source_id: str
    change_id: str
    # Held from the read of the change's cap to the write of its rows, so the decisions
    # one run splits at once never queue past it together; the source's lease keeps
    # every other run out.
    queueing: asyncio.Lock = field(default_factory=asyncio.Lock, compare=False, repr=False)
    # The other sources' documents the run left unasked to be mined again: an ask did not
    # reach them (`decision_moves.mine_again`), or a purge was not confirmed (`_asks_skipped`).
    unasked: set[DocRef] = field(default_factory=set, compare=False, repr=False)

    def copy_address(self, address: str) -> str:
        """The address the copy of the source's document at `address` in the collection
        takes in the mirror (`mirror_uri`), whose list a per-item read checks."""
        return mirror_uri(address, self.source_id)


@dataclass(frozen=True, slots=True)
class _Read:
    """One kept decision as read: its served head, its versions, its own edges in every
    state, the source's documents among their addresses, and the plan over them."""

    memory_key: str
    head: MemoryRow
    versions: list[VersionRead]
    edges: list[LineageEdge]
    items: frozenset[DocRef]
    plan: SplitPlan


async def _read(
    org: str, collection: str, source_name: str, found: Mapping[str, Found]
) -> dict[str, _Read]:
    """The decisions of `found`, read with their own edges, as a narrowing of
    `source_name` splits them: their versions are read here, with no edge, since the
    split reads the edges of `found`. A decision whose versions read none, the extractor
    holding no active record of it, is absent."""
    keys = sorted(found)
    with own_write_reads():
        versions = await decision_versions_read.versions(
            org, collection, keys, with_proposals=True, with_edges=False, writer=EXTRACTOR_WRITER
        )
    out: dict[str, _Read] = {}
    for k in keys:
        held = versions.get(extractor_key(collection, k))
        if not held:
            continue
        head, own = found[k].row, found[k].edges
        items = decision_moves.source_items(collection, source_name, own)
        out[k] = _Read(k, head, held, own, items, split(held, own, items))
    return out


def _scenario(versions: Sequence[VersionRead]) -> str:
    """The scenario the active version of `versions` states; '' for none active."""
    active = active_version(versions)
    held = next((v for v in versions if v.version_id == active), None)
    return "" if held is None else str(held.texts.get("scenario") or "")


def _retires(found: Found, read: _Read | None) -> bool:
    """Whether a narrowing retires the unreviewed decision `found` another source supports
    too, whose item's words would otherwise stay readable to every reader of the
    collection: a version only the source's documents support (`move`), or one a document
    of the source wrote that the other source keeps live (`rederive`); or its versions read
    none (`read` None), so which of them a document of the source gave is not known."""
    if found.frozen:
        return False
    return read is None or bool(read.plan.moving or read.plan.rederived)


async def preview(
    org: str, collection: str, source_name: str
) -> tuple[MoveCounts, list[Affected]] | None:
    """What a narrowing of `source_name` does with the decisions of `collection`, from one
    read of their lineage (`decision_moves.narrowing_preview`): how many move whole and
    how many retire, the unreviewed ones another source supports that it retires
    (`_retires`) among them, and the kept decisions it splits that have a version that
    moves or is stated again, by key: one whose every version stays as it is reads the
    same to every reader of the collection after the split, so it is not listed. A
    preview of this moment: mining changes it.

    The heads are read whatever the caller may read (`decision_moves.extractor_heads`),
    and a decision is stored only in the collection itself, carrying the removal entries
    of the documents it was mined from. So None, before any read, for a caller whose
    label scope leaves a row of the collection out (`LabelScope.leaves_out`), its removals
    unread included: a count or a key could be of a decision it is not served, and which
    versions of another move depends on the copies it is not served. A caller served
    every row is answered every decision, a sensitive one with no scenario."""
    held = await label_scope.scope(org, [collection])
    if held.leaves_out(collection):
        return None
    counts, found = await decision_moves.narrowing_preview(org, collection, source_name)
    reads = await _read(org, collection, source_name, found) if found else {}
    retiring = sum(1 for k, f in found.items() if _retires(f, reads.get(k)))
    affected = [
        Affected(
            k,
            _scenario(r.versions) if r.head.sensitivity != "high" else "",
            r.plan.moving,
            r.plan.staying,
            r.plan.rederived,
        )
        for k, r in sorted(reads.items())
        if found[k].frozen and (r.plan.moving or r.plan.rederived)
    ]
    return MoveCounts(counts.move, counts.retire + retiring), affected


async def narrow(
    org: str,
    *,
    collection: str,
    mirror_of: Callable[[], Awaitable[str]],
    source_name: str,
    source_id: str,
    change_id: str,
    spent: Callable[[], bool],
) -> Narrowed:
    """A source of `collection` read by the whole collection is now read per item: its
    unreviewed decisions retire, and so does each unreviewed one another source supports
    that holds words only a document of it gave (`_retires`), and each kept decision an
    item of it supports is split (`_narrow_one`) into the collection's mirror, which
    `mirror_of` answers (made when the collection has none and a decision is split), as the
    sync worker. `source_id` names the source's copies in the mirror
    (`_Change.copy_address`). `change_id` names the change the versions stated again are
    queued under, the same on every run of one switch. No decision's retire or split starts
    once `spent` answers True: each one not started is left `later`, for the next run. One
    run of the source at a time, under its lease: a run that finds another holding it does
    nothing (`running`). Nothing is split before every live server reads a scoped decision
    key (`decision_gates.scope_ready`): such a run answers `waiting`, which its callers
    hold the source's copies for as for a decision left, unless no decision holds an edge
    from the source's documents (`_supported`), when there is nothing to wait for."""
    if not await decision_gates.scope_ready():
        return Narrowed(waiting=await _supported(org, collection, source_name))
    lease = await leases.take(
        f"decision_narrowing:{org}:{collection}:{source_name}", ttl_s=LEASE_TTL_S
    )
    if lease is None:
        return Narrowed(running=True)
    async with lease.renewed():
        return await _narrow(org, collection, mirror_of, source_name, source_id, change_id, spent)


async def _supported(org: str, collection: str, source_name: str) -> bool:
    """Whether a decision of `collection` holds a live or kept edge from `source_name`'s
    documents there: one keyed read of the edges, which reads no scoped key."""
    with decision_reads(), own_write_reads():
        keys = await store.source_keys(org, collection, source_name, SUPPORTING_STATES, limit=1)
    return bool(keys)


async def _narrow(
    org: str,
    collection: str,
    mirror_of: Callable[[], Awaitable[str]],
    source_name: str,
    source_id: str,
    change_id: str,
    spent: Callable[[], bool],
) -> Narrowed:
    """`narrow`'s run, under the source's lease, from one read of the source's lineage
    (`decision_moves.narrowing_of`). An unreviewed decision that a person stood behind
    since that read is left `kept`, for the next run to split, and one a person stands
    behind whose versions read none (`_read`) is left `unread`, keeping the source's
    edges, until a run reads them; an unreviewed one retires (`_retires`)."""
    out = Narrowed()
    unasked: set[DocRef] = set()  # `_Change.unasked`, which the run's retires add to too
    with acting_as(SYNC_WORKER_ACTOR):
        unreviewed, found = await decision_moves.narrowing_of(org, collection, source_name)
        out.retired, out.left = await decision_moves.retire_unreviewed(
            org, collection, source_name, unreviewed, spent=spent
        )
        reads = await _read(org, collection, source_name, found) if found else {}
        unread = sorted(k for k, f in found.items() if f.frozen and k not in reads)
        out.left |= dict.fromkeys(unread, "unread")
        shared = {k: str(f.row.memory_id) for k, f in found.items() if _retires(f, reads.get(k))}
        if shared:
            retired, held = await decision_moves.retire_shared(
                org, collection, source_name, shared, spent=spent, unasked=unasked
            )
            out.retired += retired
            out.left |= held
        keys = sorted(k for k, r in reads.items() if found[k].frozen and r.plan.affected)
        if not keys:
            out.unasked = len(unasked)
            return out
        mirror = await mirror_of()
        change = _Change(
            org, collection, mirror, source_name, source_id, change_id, unasked=unasked
        )
        await ensure_kind_schema(org, change.mirror, KINDS[SCHEMA_NAME])
        got = await _split_all(change, reads, keys, spent)
    out.unasked = len(unasked)
    for k, outcome in zip(keys, got, strict=True):
        if isinstance(outcome, BaseException):
            log.warning("decision %s/%s not split: %s", collection, k, outcome)
            out.left[k] = "failed"
            continue
        done, left = outcome
        if left:
            out.left[k] = left
        elif done == "moved":
            out.moved.append(k)
        elif done == "split":
            out.split.append(k)
    return out


async def _split_all(
    change: _Change, reads: Mapping[str, _Read], keys: Sequence[str], spent: Callable[[], bool]
) -> list[tuple[Outcome, str] | BaseException]:
    """`_started` for each of `keys`, `decision_moves.MOVES_AT_ONCE` at a time, the outcome
    or what it raised in the order of `keys`. Decisions of one base key (`decision:<hex>`,
    the part before any `~`) go one after another: they derive the same mirror keys for a
    part of one list origin (`under_origin`), and a move judges the key it writes at under
    its own decision's review lease alone (`decision_moves.move`), so two of them run at
    once could both find the key free and land there together."""
    by_base: dict[str, list[str]] = {}
    for k in keys:
        by_base.setdefault(k.partition("~")[0], []).append(k)
    got: dict[str, tuple[Outcome, str] | BaseException] = {}

    async def in_turn(of_base: list[str]) -> None:
        for k in of_base:
            try:
                got[k] = await _started(change, reads[k], spent)
            except Exception as e:  # noqa: BLE001 — one decision's failure must not stop the rest of its base key
                got[k] = e

    groups = list(by_base.values())
    done = await bounded_gather(
        decision_moves.MOVES_AT_ONCE, (in_turn(g) for g in groups), return_exceptions=True
    )
    for of_base, result in zip(groups, done, strict=True):
        if isinstance(result, BaseException):
            for k in of_base:
                got.setdefault(k, result)
    return [got[k] for k in keys]


async def _started(change: _Change, read: _Read, spent: Callable[[], bool]) -> tuple[Outcome, str]:
    """`_narrow_one`, unless the run's time is spent before it starts (`later`): a split
    once started runs to its end, its settle never cut by the run's time."""
    if spent():
        return "none", "later"
    return await _narrow_one(change, read)


async def _narrow_one(change: _Change, read: _Read) -> tuple[Outcome, str]:
    """Split one kept decision: the mirror's copies of the parts that leave first, then
    the collection's side. What was done, and '' or why the decision was left (`busy`,
    `refused`, `changed`, `purging`, `edited`, `unrecorded`, or a move's reason). The part
    that would keep the decision's id when nothing stays is copied like the others when an
    earlier run left a copy of it already (`_copied_before`), which is then reused, never
    made twice, and the decision is left `unrecorded` while that copy, not whole, waits on
    a record (`_waits`), or `refused` while the key holds a record past the copy's
    (`_copied`). What an earlier run's move of the decision left in the mirror at
    a key no move of this run goes on at is removed first (`_moves_left`), whatever the
    run does next, so a decision left `edited` keeps none of it there once its removal
    goes through, but the rows a write made there since keeps. A split that would lose a
    writer's own edit (`_edit_lost`) copies nothing and leaves the decision `edited`: the
    edit is judged before `_moves_left`'s `busy` or `refused`, the wait or the record past
    the copy's gives the reason, since rows of the mirror the caller may not be admitted
    to decide those, and an edit that cannot be judged yet leaves it `busy`, whatever
    those answer. Only a wait on a row with no record at the keeping part's key comes
    first: such a row may be another writer's, and then the decision moves whole with its
    edit, so the edit is not judged until a record tells. A lost edit leaves the decision
    `unrecorded` instead, unnamed, when the earlier copy taken is one only its texts and
    times tell from a mined decision (`_told_apart`): a mining's record at that key could
    be taken so, and without it the decision moves whole with its edit. A judgment of
    that copy that waits on a version the Postgres authority's journal holds and
    ClickHouse lacks leaves the decision `busy` (`_cited`)."""
    plan = read.plan
    seen = await decision_review.reviewed_state(
        change.org, change.collection, str(read.head.memory_id)
    )
    if seen[0] != int(read.head.version):
        return "none", "changed"
    q = await _queueing(change, read)
    leaving = _leaving(plan, q)
    stays = len(leaving) < len(plan.versions)
    if stays and await decision_purge.mutations_behind():
        return "none", "busy"
    keeper = None if stays else plan.keeper
    held = await _records(change.org, change.collection, read.memory_key)
    own = await _own(change, read)
    earlier: dict[str, _Target] = {}
    # Why the keeping part's earlier copy leaves the decision once its edit is read.
    why = ""
    # Whether this run reads the writer's own edit: not when the decision moves whole under
    # its id, nor while the keeping part's key holds only a row no record states.
    read_edit = keeper is None
    # Whether a lost edit names the decision: not when only texts and times tell the
    # earlier copy taken from a mined decision.
    named = True
    if keeper is not None:
        try:
            copied = await _copied_before(change, read, _part(plan, keeper), held, own)
        except OverloadedError:
            return "none", "busy"
        if copied is not None:
            earlier[keeper], why = copied
            # A row with no record there that waits may be another writer's, not the copy's,
            # and then the decision moves whole: its edit is read once a record tells.
            read_edit = bool(earlier[keeper].copies) or why != UNRECORDED
            named = _told_apart(change, read, _part(plan, keeper), earlier[keeper])
            keeper = None
    left = await _moves_left(change, read, keeper, own)
    # The edit decides the reason before what the mirror holds does, so a row there that
    # refuses or holds the split never hides an edit a run without that row names.
    try:
        lost = read_edit and await _edit_lost(change, read, leaving, q, whole=not stays)
    except OverloadedError:
        return "none", "busy"
    if lost:
        return "none", "edited" if named else UNRECORDED
    if left:
        return "none", left
    # The keeping part's copy waits on a record, or holds one past the part's copies.
    if why:
        return "none", why
    forks: dict[str, str] = {}
    for part in plan.parts:
        if part.origin == keeper:
            continue
        # The keeping part's earlier copy was judged not to wait on a record above.
        target = earlier.get(part.origin)
        left, fork_key = await _fork(
            change, read, part, held, target, own=own, judged=target is not None
        )
        if left:
            return "none", left
        forks[part.origin] = fork_key
    if keeper is not None:
        left = await _move_keeper(change, read, keeper, seen, own)
        return ("none", left) if left else ("moved", "")
    if not stays:
        left = await _purge_whole(change, read, seen)
        return ("none", left) if left else ("moved", "")
    left, staying = await _settle(change, read, seen)
    if left:
        return "none", left
    for part in plan.parts:
        await _join(change, read, part, forks[part.origin], staying)
    return "split", ""


async def _queueing(change: _Change, read: _Read) -> decision_rederive.Queueing | None:
    """How the versions of `read` that the collection's other sources may state again are
    queued under the change (`decision_rederive.for_change`); reads only."""
    wide = {v.record_id: v.wide for v in read.plan.versions if v.action == "rederive"}
    return await decision_rederive.for_change(
        change.org,
        extractor_key(change.collection, read.memory_key),
        wide,
        read.edges,
        change.change_id,
        purging=read.plan.moving,
    )


def _leaving(plan: SplitPlan, q: decision_rederive.Queueing | None) -> frozenset[str]:
    """The versions that leave the collection's decision: those that move, and those to
    state again that `q` neither queues nor finds stated again already."""
    kept = {*q.sources, *q.restated} if q is not None else set()
    return frozenset({*plan.moving, *(r for r in plan.rederived if r not in kept)})


async def _edit_lost(
    change: _Change,
    read: _Read,
    leaving: Collection[str],
    q: decision_rederive.Queueing | None,
    *,
    whole: bool,
) -> bool:
    """Whether a split of `read` that does not move it whole would lose a writer's own
    edit (`_edits`), which no copy holds, the copies being built from the records: a purge
    of the `whole` decision loses every one, so it always reads them, and a settle the
    head's when its row moves off the version it serves (`moves_row`, with the versions
    that leave and those `q` strips to be stated again), so it reads them only then."""
    restating = q.sources if q is not None else ()
    if not whole and not moves_row(active_version(read.versions), leaving, restating):
        return False
    head, any_version = await _edits(change, read)
    return head or (whole and any_version)


async def _edits(change: _Change, read: _Read) -> tuple[bool, bool]:
    """Whether the decision's head, and whether any of its memory versions whose text a
    redaction has not replaced, holds a writer's own edit through `memory.update_by_id`,
    which wrote the row and no record, so the row and its memory versions alone hold it:
    text no record of the key states, in any state, read where a redaction reads them
    (`kind_records`, with each record's fields as they stand). The head is judged by its
    content hash, one that cannot be read counting as an edit, and a memory version as
    `versions_of_records` matches the records to it. A version the extractor retired is
    no edit: its record stays, tombstoned, and its memory versions keep its text
    (`decision_current.retire_versions`). OverloadedError while the Postgres authority's
    journal holds a memory version ClickHouse, which the versions are read from, lacks:
    that version would go unjudged."""
    org, namespace, key = change.org, change.collection, read.memory_key
    with decision_reads(), own_write_reads():
        history, stamps = await asyncio.gather(
            store.key_history(org, namespace, key),
            kind_records((org, namespace, *EXTRACTOR_WRITER, key), [SCHEMA_NAME], current=True),
        )
    await decision_moves.require_delivered(
        org,
        namespace,
        key,
        {*history.memory_ids, str(read.head.memory_id)},
        [v.version for v in history.versions],
    )
    stated = {h for s in stamps for h in statement_hashes(s.record_json, s.schema)}
    matched = versions_of_records(history.versions, stamps)
    held = {n for versions in matched.values() for n in versions}
    head = row_content_sha256(read.head) not in stated
    return head, any(
        v.version not in held and v.version not in history.redacted for v in history.versions
    )


async def _records(org: str, namespace: str, memory_key: str) -> dict[str, KindRecord]:
    """The extractor's records of the decision, active and superseded, by record id."""
    with own_write_reads():
        held = await records.kind_record_history(
            org, namespace, SCHEMA_NAME, [(memory_key, *EXTRACTOR_WRITER)]
        )
    return {r.record_id: r for r in held}


@dataclass(frozen=True, slots=True)
class _Target:
    """The mirror's decision a part is copied into, as read: its key, the extractor's
    records there oldest first, its served head (None for none) and the edges that are not
    deleted, by document, of that head, or of every row the key held while it holds
    records and serves none; and the key's memory versions with what each row cites,
    oldest first, read only where they judge whether a mining wrote its records (`_cited`),
    None otherwise."""

    key: str
    copies: list[KindRecord]
    head: MemoryRow | None
    edges: dict[DocRef, LineageEdge]
    versions: tuple[CitedVersion, ...] | None = None

    @property
    def empty(self) -> bool:
        """Whether the key holds no record of the extractor's and serves no row."""
        return not self.copies and self.head is None


def _part(plan: SplitPlan, origin: str) -> Part:
    return next(p for p in plan.parts if p.origin == origin)


def _wanted(part: Part, held: Mapping[str, KindRecord]) -> list[KindRecord] | None:
    """The records of `part`'s versions, oldest first; None when one is no longer held."""
    wanted = [held[rid] for rid in part.record_ids if rid in held]
    return wanted if len(wanted) == len(part.record_ids) else None


async def _target(
    change: _Change,
    read: _Read,
    part: Part,
    wanted: Sequence[KindRecord],
    own_ids: Collection[str],
) -> _Target:
    """The mirror's decision of `part`, whose versions' records are `wanted`: at the
    decision's key under the part's list origin (`_part_keys`, then `recorded_key`), which
    no version's text changes, so a version a settle stripped or a source stated again
    since names the same key, or at the other key form while a copy of the part a split
    began there is. A mining of the item's copy derives that key too, so
    a split run after the copies retired (an owed one) can find there the decision the
    mirror mined from the copy, which names the mirror's document and is no copy of the
    part (`_mined`), served or retired by the cascade, which keeps its records and turns
    its edges `retired`: the part's decision then goes at that key disambiguated by the
    part's scope (`disambiguated`), beside the mined one, which the item's list alone
    reads as well.
    While the key under the list origin holds no copy of the part, the disambiguated key
    is the part's once it holds anything, so a later run finds the copy there whatever
    mining did to the mined decision since: withdrew it or dropped its edge. A key that
    holds only another decision's live or kept edges (`_edged`) is taken as a mined one
    is: the part goes beside it. A key that serves a row and holds no record, no mined
    decision's and none of the decision's own memory ids (`own_ids`), may hold a copy
    whose record has not landed (`_maybe_copy`): the copy goes on from it there, or waits
    on its record (`_copy_part`); at the other key form only while the key the run
    derives holds neither a copy nor such a row, since before the mark the other form is
    the key a mining of the item's copy derives. A copy at the other key form that holds
    a record past the part's (`_goes_on`) gives way to a copy at the key the run derives,
    or to a row there no record states that the copy may take (`_maybe_copy`), which an
    older build that passed it over made there, so the split goes on from that one rather
    than refusing at the other form."""
    # The copy of the part's item in the mirror is its own list origin.
    copy_address = change.copy_address(part.origin)
    scope = item_scope(change.collection, change.mirror, copy_address, copy_address)
    key, other = await _part_keys(read.memory_key, scope.list_origin)
    if other == key:
        return await _target_at(change, read, part, wanted, key, scope)
    # A split begun under the other key form goes on from its copy there, never from a
    # mined decision.
    there = await _read_target(change, read, part, wanted, other)
    copied_there = _copy_of(change, read, part, wanted, there)
    if copied_there and _goes_on(part, wanted, there, change.mirror):
        return there
    target = await _target_at(change, read, part, wanted, key, scope)
    if _copy_of(change, read, part, wanted, target) or _maybe_copy(
        change, read, part, target, own_ids
    ):
        return target
    if copied_there or _maybe_copy(change, read, part, there, own_ids):
        return there
    return target


async def _target_at(
    change: _Change,
    read: _Read,
    part: Part,
    wanted: Sequence[KindRecord],
    key: str,
    scope: Scope,
) -> _Target:
    """The mirror's decision of `part` at the key the run derives, `key` (`_target`): the
    key `recorded_key` chooses, or the one beside `key` while `key` holds a mined
    decision or only another decision's edges, or the key beside holds anything."""
    copy_address = change.copy_address(part.origin)
    fork_key, _ = await recorded_key(change.org, key, scope)
    target = await _read_target(change, read, part, wanted, fork_key)
    # `recorded_key` chose the disambiguated key: a live record is there, or the
    # collection holds `key`.
    if fork_key != key or _copy_of(change, read, part, wanted, target):
        return target
    beside = await _read_target(change, read, part, wanted, disambiguated(key, scope))
    mined = (change.mirror, copy_address) in target.edges or _mined(
        change, read, part, wanted, target
    )
    if not beside.empty or mined or _edged(target):
        return beside
    return target


async def _part_keys(memory_key: str, list_origin: str) -> tuple[str, str]:
    """The key a narrowing copies a part of the decision at `memory_key` to, whose list
    origin is `list_origin`, and the other key form, where a split begun before or after
    the narrowing keys mark changed (`decision_gates.narrowing_keys_ready`) left its copy:
    the decision's base key with the digest (`under_origin`) once every live server writes
    it, else `memory_key` whole with the digest after it (`after_key`), as an older build
    writes it (rolling-upgrade rule 1124). The two are one key for a key with no suffix."""
    forms = (under_origin(memory_key, list_origin), after_key(memory_key, list_origin))
    return forms if await decision_gates.narrowing_keys_ready() else forms[::-1]


async def _read_target(
    change: _Change, read: _Read, part: Part, wanted: Sequence[KindRecord], fork_key: str
) -> _Target:
    """The mirror's decision at `fork_key` as `_Target` holds it: of a key that holds no
    record and serves no row, every edge there that is not deleted; with the key's memory
    versions and what each row cites (`_cited`) where its records alone would judge it a
    copy of `part`, whose versions' records are `wanted`, and it bears a mark a mining
    leaves (`_by_records`, `_marked`)."""
    org, mirror = change.org, change.mirror
    key = extractor_key(mirror, fork_key)
    copies = _oldest_first(await _records(org, mirror, fork_key))
    head = await _served_head(org, key)
    with decision_reads(), own_write_reads():
        there = (await decision_sources.edges_of_decisions(org, [key])).get(key, [])
    own = own_edges(None if head is None else str(head.memory_id), there)
    target = _Target(fork_key, copies, head, {e.address: e for e in own if e.state != "deleted"})
    lead = _by_records(change, read, part, wanted, target)
    if not (lead and _marked(mirror, target)):
        return target
    return dataclasses.replace(target, versions=await _cited(change, target, copies[:lead]))


async def _cited(
    change: _Change, target: _Target, records: Sequence[KindRecord]
) -> tuple[CitedVersion, ...]:
    """The memory versions of `target`'s key in the mirror with what each row cites,
    oldest first (`store.key_citations`), which judge whose `records` are (`_mining_wrote`).
    OverloadedError while the Postgres authority's journal holds a version of the key
    ClickHouse lacks that is older than the first version stating one of `records`, or
    any such version when one of them no version ClickHouse holds states
    (`decision_moves.require_delivered`): it may be the row that wrote that record. A
    later version, such as a mining's revision not delivered yet, changes no judgment, so
    it leaves the run to read a writer's own edit first."""
    with decision_reads(), own_write_reads():
        versions = await store.key_citations(change.org, change.mirror, target.key)
    firsts = [_first_stating(r, versions) for r in records]
    stating = [v for v in firsts if v is not None]
    # With a version stating each record, only an older one can change who wrote it.
    before = max(v.version for v in stating) if len(stating) == len(records) else None
    ids = {v.memory_id for v in versions}
    if target.head is not None:
        ids.add(str(target.head.memory_id))
    await decision_moves.require_delivered(
        change.org, change.mirror, target.key, ids, [v.version for v in versions], before=before
    )
    return tuple(versions)


def _edged(target: _Target) -> bool:
    """Whether `target` holds no record and serves no row but holds a live or kept edge:
    what a removal whose rows went leaves until its edges are written `deleted`. A copy
    writes its edges last, so they are another decision's, or the decision's own that
    `_moves_left` removes; a copy written there would share their sort key at a document
    both cite, and one would hide the other under FINAL."""
    return target.empty and any(e.state in SUPPORTING_STATES for e in target.edges.values())


async def _copied_before(
    change: _Change, read: _Read, part: Part, held: Mapping[str, KindRecord], own: _Own
) -> tuple[_Target, str] | None:
    """The mirror's decision of `part` (`_target`) when an earlier run left a copy of the
    part there (`_copy_of`), or may have, its records not landed (`_maybe_copy`), which
    the copy then goes on from rather than the decision moving beside it, and why that
    copy, not whole, leaves the decision once its edit is read: `refused` for a record
    past the part's copies there, another writer's or a version the part no longer holds
    (`_copied`), `unrecorded` while it waits on its row (`_waits`), '' when it goes on;
    None for none, and None for the decision's own move into the mirror that an earlier
    run began (`_move_keeper`): its records keep their ids, which a copied part's never
    do, and its rows a memory id the collection's key held (`own`), so the move goes on
    from them rather than a copy taking them, which would refuse, keep or purge a
    decision whose rows are the move's."""
    wanted = _wanted(part, held)
    if wanted is None:
        return None
    target = await _target(change, read, part, wanted, own.ids)
    copy = _copy_of(change, read, part, wanted, target)
    if not copy and not _maybe_copy(change, read, part, target, own.ids):
        return None
    if _move_left(target, held):
        return None
    if _whole(part, wanted, target):
        return target, ""
    done = _copied(wanted, target, change.mirror)
    if done is None:
        return target, "refused"
    return target, UNRECORDED if await _waits(change, read, wanted, target, done) else ""


def _move_left(target: _Target, held: Mapping[str, KindRecord]) -> bool:
    """Whether `target` holds what a move of the decision whole began there
    (`_move_keeper`): records under the ids the decision's own records hold, which a move
    keeps and a copy of a part never takes."""
    return any(c.record_id in held for c in target.copies)


async def _fork(
    change: _Change,
    read: _Read,
    part: Part,
    held: Mapping[str, KindRecord],
    target: _Target | None = None,
    *,
    own: _Own,
    judged: bool = False,
) -> tuple[str, str]:
    """Copy `part` into its decision of the mirror (`_target`, unless the caller read it
    as `target`; `busy` while a version of the key the Postgres authority's journal holds
    and ClickHouse lacks may judge it, `_cited`): each version oldest first, then the
    decision's review records, then, last, the part's edges (`_copy_part`). A repeat goes
    on from the copy an earlier run left, cut off or outgrown by its part since
    (`_copied`), and takes a whole one (`_whole`) as it is, copying only review records it
    lacks. Nothing is copied onto what a move of the decision whole left at that key
    (`_move_left`), which the run removes first (`_moves_left`), so no row of the mirror
    keeps the decision's memory id while the collection holds it: `busy` while any of it
    is there. Nor is a first copy written at a key a decision's link names, or while those
    links cannot be read (`decision_lineage_links.key_named`), as a purge there confirmed
    with a holder's set not sent leaves one: `busy`. A key that holds only another
    decision's edges (`_edged`) is purged whole first (`_clear_edged`), and the part is
    copied there once that purge is confirmed and no link names the key: `busy` until
    then. Nothing is written over a decision the mirror mined (`_mined`): `refused`. Nor
    over a row no record at the key states that the copy cannot take for its own
    (`_copy_part`), unless the caller already judged `target` so (`judged`, as
    `_copied_before` does); a row under one of the decision's memory ids (`own`) is its
    own move's, never a copy's.
    ('', the key), or (why, '')."""
    wanted = _wanted(part, held)
    if wanted is None:
        return "changed", ""
    try:
        if target is None:
            target = await _target(change, read, part, wanted, own.ids)
    except OverloadedError:
        return "busy", ""
    if _move_left(target, held):
        return "busy", ""
    if _edged(target):
        if left := await _clear_edged(change, target):
            return left, ""
        try:
            target = await _read_target(change, read, part, wanted, target.key)
        except OverloadedError:
            return "busy", ""
        if _edged(target):
            return "busy", ""
    if (target.copies and target.head is None) or _mined(change, read, part, wanted, target):
        return "refused", ""
    if target.head is not None and _whole(part, wanted, target):
        await _copy_reviews(change, read, wanted, target.key, str(target.head.memory_id))
        return "", target.key
    if target.empty and await decision_lineage_links.key_named(
        change.org, change.mirror, target.key
    ):
        return "busy", ""
    left = await _copy_part(change, read, part, wanted, target, judged=judged)
    return (left, "") if left else ("", target.key)


async def _clear_edged(change: _Change, target: _Target) -> str:
    """Purge whole the mirror's key of `target`, which holds no record and serves no row
    but holds another decision's live or kept edges (`_edged`), with whatever history of
    theirs is there, as a keeper move purges the key it moves to (`_keeper_key`): under
    the review lease of every memory id those versions and edges carry, while the key
    holds no head, each link to the key dropped (`decision_moves.purge_left`). Nothing
    else removes such edges: a removal not confirmed, or an edge a document's new copy
    repointed after a removal confirmed, leaves them. `target` holds every edge of the key
    that is not deleted: the edges read with FINAL serve one row per document of a key
    (the table's sort key names no memory id), as `_rows_at` reads them. '' once the
    purge is confirmed and no link names the key; `busy` until then, or `refused` for a
    row of theirs that stands there, a tombstone too."""
    ids = (await _ids_at(change, [target.key])).get(target.key, set())
    ids |= {str(e.memory_id) for e in target.edges.values() if e.state in SUPPORTING_STATES}
    return await decision_moves.purge_left(change.org, change.mirror, target.key, ids)


def _whole(part: Part, wanted: Sequence[KindRecord], target: _Target) -> bool:
    """Whether `target` holds a whole copy of `part` as the part stands now: the part's
    edges, which a copy writes last, and a version said when each of the part's versions
    `wanted` was. A settle of the change cut before it dropped the source's edges leaves
    such a copy: it purges versions whose copies stay and strips versions whose copies
    keep their words, and the next run settles from it."""
    if not any(e.address in target.edges for e in part.edges):
        return False
    return not Counter(r.valid_at for r in wanted) - Counter(c.valid_at for c in target.copies)


def _copy_of(
    change: _Change, read: _Read, part: Part, wanted: Sequence[KindRecord], target: _Target
) -> bool:
    """Whether `target` holds a copy of `part`, whose versions' records are `wanted`: whole
    (`_whole`) or one whose first records copy the part's first versions (`_leading`),
    judged by the records it holds before any row's citation, so never a key that holds
    none (`_maybe_copy`), and never a decision the mirror mined (`_mined`), whose texts and
    times may be the part's own. Records past those copies, another writer's or versions
    the part no longer holds, leave it a copy nothing more is written to (`refused`:
    `_copied_before`, `_copy_part`)."""
    if not target.copies or _mined(change, read, part, wanted, target):
        return False
    return _whole(part, wanted, target) or _leading(wanted, target.copies) > 0


def _goes_on(part: Part, wanted: Sequence[KindRecord], target: _Target, mirror: str) -> bool:
    """Whether a copy of `part` at `target` can be gone on from: whole (`_whole`), which
    the copy takes as it is, or holding the part's first versions and nothing past them
    (`_copied`)."""
    return _whole(part, wanted, target) or _copied(wanted, target, mirror) is not None


def _maybe_copy(
    change: _Change, read: _Read, part: Part, target: _Target, own_ids: Collection[str]
) -> bool:
    """Whether `target` serves a row and holds no record, and is no decision the mirror
    mined (`_mined`) nor a row under one of the decision's own memory ids (`own_ids`,
    every one the collection's key held), which a move of it whole stopped before its
    records leaves, each version under the id it had, and goes on from (`_move_keeper`;
    a copy draws a memory id of its own): a copy of the part whose records have not
    landed may be there, so the run goes on from it or waits on it (`_copy_part`) rather
    than copying the part to another key."""
    if target.head is None or target.copies:
        return False
    if str(target.head.memory_id) in own_ids:
        return False
    return not _mined(change, read, part, (), target)


def _head_unstated(target: _Target) -> bool:
    """Whether `target` serves a row whose text no record at its key states: the row's
    `row_content_sha256` against the `statement_hashes` of the records ClickHouse holds at
    the key (`_records`, active and superseded), a row whose hash cannot be read included.
    A mining writes its row before its record, and so does a copy (`_write_decision`, for
    every version), so such a row may be either's, its record not written or, under
    Postgres, not sent yet: `_waits` judges whether the copy may take it for its own."""
    if target.head is None:
        return False
    stated = {h for c in target.copies for h in statement_hashes(c.record_json, SCHEMA_NAME)}
    return row_content_sha256(target.head) not in stated


async def _waits(
    change: _Change, read: _Read, wanted: Sequence[KindRecord], target: _Target, done: int
) -> bool:
    """Whether the copy at `target` of a part whose versions' records are `wanted`, of
    which it holds the first `done` (`_copied`), waits on a record (`unrecorded`) rather
    than going on: the key serves a row no record ClickHouse holds there states
    (`_head_unstated`), and that row may be another's than the copy's own cut off between
    its row and its record, which the copy writes again over its served hash, with its
    record. A copy that holds every version's record writes no version, only the review
    records and its edges onto its own id, so it never waits. Otherwise the row may be
    another's when
    - it states no text of the version the copy writes next (`wanted[done]`, `_copied`):
      another writer's, such as a mining's revision, an edit or a redaction of the copy;
    - it cites a document of the mirror while the collection's decision does not: a
      mining's revision, whatever its text, since the copy's rows cite what the decision
      cites;
    - the key holds no record and the collection's decision cites the mirror, as one a
      widening moved into it does: a mining of the item's copy writes such a row first,
      citing the mirror as the copy would, and its text may be the part's own, so
      nothing tells the two apart (`_mined`);
    - under Postgres, a record at the key that ClickHouse lacks states it
      (`_stated_unlanded`): a copy whose record send is pending, which the copy would
      write twice once it lands.
    Under ClickHouse alone a record write lands or fails at once, so a row of the
    decision's part that its records lack is otherwise the copy's own."""
    if done >= len(wanted) or not _head_unstated(target):
        return False
    text = row_content_sha256(target.head)
    if text not in statement_hashes(wanted[done].record_json, SCHEMA_NAME):
        return True
    widened = _cites(read.head, change.mirror)
    if not widened and _cites(target.head, change.mirror):
        return True
    if widened and not target.copies:
        return True
    return pg.enabled() and text in await _stated_unlanded(change, target)


async def _stated_unlanded(change: _Change, target: _Target) -> set[str]:
    """The `statement_hashes` of the extractor's records at `target`'s key as the
    Postgres authority holds them too, its pending record sends among them, which
    ClickHouse may lack (`kind_records`, the read `_edits` makes)."""
    key = (change.org, change.mirror, *EXTRACTOR_WRITER, target.key)
    with decision_reads(), own_write_reads():
        stamps = await kind_records(key, [SCHEMA_NAME], current=True)
    return {h for s in stamps for h in statement_hashes(s.record_json, s.schema)}


def _mined(
    change: _Change, read: _Read, part: Part, wanted: Sequence[KindRecord], target: _Target
) -> bool:
    """Whether `target` is a decision the mirror mined, never a copy of `part`, whose
    versions' records are `wanted`. It holds no edge at a document of the part: a part's
    edges are at the collection's documents, and a copy writes those alone, last
    (`_copy_part`), so such an edge marks a copy, and an edge at a document of the mirror
    never does. A mining writes its row citing the document it read first, then its
    record, then its edge there, and the cascade keeps a retired one's edges.
    For a decision no widening moved, whose copies' rows cite what it cites, the records
    judge first (`_by_records`): a key whose first records copy the part's first versions
    is mined only when a mining wrote its first record, the first memory version stating
    it citing a document of the mirror, or no version ClickHouse holds stating it
    (`_mining_wrote`): whoever wrote that record first holds the key, and a later record
    a mining wrote is past the copy (`_copied`). Those versions are read only while the
    key bears a mark a mining leaves (`_marked`); without one, no mining wrote there. So a
    copy a mining revised since, whose row, record and edge name the mirror's document,
    stays the copy, even when the revision states the part's next version said when it
    was, and a mined decision whose first record states the part's first version, said
    when it was, stays mined, however it was revised since. Any other key that names a
    document of the mirror, by an edge there that is not deleted or by its head's
    citation (`source_resource_id`), is mined. A copy's rows cite what the collection
    decision's head cites, which is a document of the mirror for a decision a widening
    moved into the collection: for that one the citations tell nothing, and a target that
    holds no edge yet (a mining's first rows, or a copy stopped before its edges) is
    judged by its texts and times."""
    mirror = change.mirror
    if not {e.address for e in part.edges}.isdisjoint(target.edges):
        return False
    if _by_records(change, read, part, wanted, target):
        if not _marked(mirror, target):
            return False
        return target.versions is None or _mining_wrote(target.copies[0], target.versions, mirror)
    if any(ns == mirror for ns, _ in target.edges):
        return True
    return not _cites(read.head, mirror) and _cites(target.head, mirror)


def _by_records(
    change: _Change, read: _Read, part: Part, wanted: Sequence[KindRecord], target: _Target
) -> int:
    """How many of `target`'s first records copy `part`'s first versions, whose records
    are `wanted` (`_leading`), where those records judge whether it is the part's copy
    before any row's citation (`_mined`): at a key that holds no edge of the part, for a
    decision no widening moved, whose copies cite what it cites; 0 elsewhere."""
    if _cites(read.head, change.mirror):
        return 0
    if not {e.address for e in part.edges}.isdisjoint(target.edges):
        return 0
    return _leading(wanted, target.copies)


def _marked(mirror: str, target: _Target) -> bool:
    """Whether `target` bears a mark a mining leaves: it serves no row, as a decision the
    cascade retired keeps its records, or its served row or an edge it holds names a
    document of the mirror."""
    if target.head is None or _cites(target.head, mirror):
        return True
    return any(ns == mirror for ns, _ in target.edges)


def _mining_wrote(record: KindRecord, versions: Sequence[CitedVersion], mirror: str) -> bool:
    """Whether a mining wrote `record` at the key whose memory `versions` (oldest first)
    are given: the first version stating it (`_first_stating`) cites a document of the
    mirror, or no version states it, so nothing tells whose it is."""
    first = _first_stating(record, versions)
    return first is None or _names(first.cites, mirror)


def _first_stating(record: KindRecord, versions: Sequence[CitedVersion]) -> CitedVersion | None:
    """The first of `versions` (oldest first) whose text `record` states
    (`statement_hashes`): the row written with it. None for none."""
    stated = statement_hashes(record.record_json, SCHEMA_NAME)
    return next((v for v in versions if v.content_sha256 in stated), None)


def _told_apart(change: _Change, read: _Read, part: Part, target: _Target) -> bool:
    """Whether something besides texts and times tells the copy of `part` at `target` from
    a decision the mirror mined: the part's edges there, which only a copy writes, or, for
    a decision no widening moved, the citations of its rows (`_mined`). For a decision a
    widening moved into the collection, a mining's record before its edge may state the
    part's version said when it was, and is taken for the copy."""
    if not _cites(read.head, change.mirror):
        return True
    return not {e.address for e in part.edges}.isdisjoint(target.edges)


def _cites(row: MemoryRow | None, namespace: str) -> bool:
    """Whether `row` cites a document of `namespace` (`knowledge:<namespace>/...`)."""
    return row is not None and _names(row.source_resource_id or "", namespace)


def _names(resource_id: str, namespace: str) -> bool:
    """Whether the citation `resource_id` names a document of `namespace`."""
    cited = parse_citation(resource_id)
    return cited is not None and cited[0] == namespace


async def _copy_part(
    change: _Change,
    read: _Read,
    part: Part,
    wanted: Sequence[KindRecord],
    target: _Target,
    *,
    judged: bool = False,
) -> str:
    """The versions of `part` that `target` lacks (`_copied`), oldest first, each with
    `scope` and `origin_item` the address of its item's copy in the mirror
    (`_Change.copy_address`), through the extractor's write, the first under a key the
    mirror does not hold and each next over the copy's served hash, keeping the decision's
    pin; then the decision's review records (`_copy_reviews`); then the part's edges with
    the copies' record ids (`_copy_edges`).
    Nothing is written while the key serves a row no record there states that the copy
    cannot take for its own (`_waits`, unless the caller already judged `target` so and
    found none: `judged`): the copy waits (`unrecorded`), so the decision's review records
    never go onto the id of a row a mining wrote whose record has not landed and no
    version is copied twice. Nor while it holds a record past the part's copies there,
    such as a mining's revision of the copy (`_copied`): no other writer's text is written
    over, and no later run changes that (`refused`).
    '' or why it stopped (`refused`: the key holds anything else, or moved since;
    `unrecorded`)."""
    org, mirror = change.org, change.mirror
    copy_address = change.copy_address(part.origin)
    done = _copied(wanted, target, mirror)
    if done is None:
        return "refused"
    if not judged and await _waits(change, read, wanted, target, done):
        return UNRECORDED
    head = target.head
    over, memory_id = ("absent", "") if head is None else (served_sha256(head), str(head.memory_id))
    ids = {rid: c.record_id for rid, c in zip(part.record_ids, target.copies, strict=False)}
    label = stored_label(row_label(read.head), None)
    pin = await carried_pin(read.head)
    # The fields the copy sets itself, which the write judges as its own.
    sent = {"scope": copy_address, "origin_item": copy_address}
    for rid, rec in zip(part.record_ids[done:], wanted[done:], strict=True):
        record = {**parse_record_json(rec.record_json), **sent}
        try:
            written = await copy_version(
                org,
                mirror,
                target.key,
                record,
                sent=sent,
                tags=list(read.head.tags or ()),
                said_at=as_aware_utc(rec.valid_at) if rec.valid_at else None,
                source_class=kept_class(None, read.head, rec),
                source_resource_id=read.head.source_resource_id or "",
                if_match_sha256=over,
                label=label,
                carried_pin=pin,
            )
        except PreconditionFailedError:
            return "refused"
        ids[rid] = written.record_id
        over = served_content_sha256(served_row_value(written.row))
        memory_id = memory_id or str(written.row["memory_id"])
    await _copy_reviews(change, read, wanted, target.key, memory_id)
    key = extractor_key(mirror, target.key)
    await _copy_edges(org, part, copy_address, key, memory_id, ids, target.edges)
    return ""


async def _copy_reviews(
    change: _Change, read: _Read, wanted: Sequence[KindRecord], fork_key: str, memory_id: str
) -> None:
    """The decision's review records on its copy `memory_id` at `fork_key` of the versions
    `wanted`, each review id once, a reason or note only on a record about their text
    alone (`store.copy_reviews`), and the attestation they project. RuntimeError when the
    copy wrote fewer records than it read, so no edge marks the copy whole and the next
    run copies them again."""
    copied = await store.copy_reviews(
        change.org,
        str(read.head.memory_id),
        from_namespace=change.collection,
        to_namespace=change.mirror,
        to_memory_id=memory_id,
        to_key=fork_key,
        hashes={h for r in wanted for h in statement_hashes(r.record_json, SCHEMA_NAME)},
    )
    if not copied:
        raise RuntimeError("review records written short")
    await decision_review.project_copied(
        change.org, change.mirror, memory_id, actor=SYNC_WORKER_ACTOR
    )


def _oldest_first(held: Mapping[str, KindRecord]) -> list[KindRecord]:
    return [held[s.record_id] for s in oldest_first([stamp_of(r) for r in held.values()])]


def _copied(wanted: Sequence[KindRecord], target: _Target, mirror: str) -> int | None:
    """How many of the part's versions `wanted` the mirror's records at `target` hold, both
    oldest first: each of them the copy's of the part's version in its place (`_copy_run`).
    None when the key holds anything else: another decision, a record past the copy's,
    which a mining's revision of the copy writes, or a copy of versions the part no
    longer holds in that order."""
    done = _copy_run(wanted, target, mirror)
    return done if done == len(target.copies) else None


def _copy_run(wanted: Sequence[KindRecord], target: _Target, mirror: str) -> int:
    """How many of `target`'s first records copy the part's first versions `wanted`
    (`_leading`) before the first that a mining wrote (`_mining_wrote`), where the key's
    memory versions were read (`_Target.versions`): a mining's revision of the copy may
    state the part's next version said when it was, and is no version of the copy's."""
    done = _leading(wanted, target.copies)
    if target.versions is None:
        return done
    versions = target.versions
    return next(
        (i for i, c in enumerate(target.copies[:done]) if _mining_wrote(c, versions, mirror)),
        done,
    )


def _leading(wanted: Sequence[KindRecord], copies: Sequence[KindRecord]) -> int:
    """How many of the mirror's records `copies`, oldest first, copy the part's versions
    `wanted`, oldest first, before the first that does not: each said when its version
    was and stating its texts."""
    done = 0
    for version, copy in zip(wanted, copies, strict=False):
        if version.valid_at is not None and version.valid_at != copy.valid_at:
            break
        texts = record_texts(parse_record_json(version.record_json))
        if texts != record_texts(parse_record_json(copy.record_json)):
            break
        done += 1
    return done


async def _served_head(org: str, key: MemoryKey) -> MemoryRow | None:
    """The extractor's served row of `key`, read where its last write went; None for none
    and for a tombstone."""
    ident = (org, *key)
    with decision_reads(), own_write_reads():
        rows = await memory_rows_by_identity_keys([ident], sequential=True)
    row = rows.get(ident)
    return row if row is not None and served(row) else None


async def _copy_edges(
    org: str,
    part: Part,
    scope: str,
    key: MemoryKey,
    memory_id: str,
    ids: Mapping[str, str],
    stored: Mapping[DocRef, LineageEdge],
) -> None:
    """The edges of `part` on the mirror's copy at `key` (`_copied_edge`) under `scope`,
    whose own edges are `stored`: each written where the copy holds no edge at its
    document, or holds one naming other versions, which is dropped first, as a copy the
    part outgrew holds."""
    copied = (_copied_edge(e, key, memory_id, scope, ids) for e in part.edges)
    stale = [
        c
        for c in copied
        if c is not None and ((e := stored.get(c.address)) is None or tagged(e) != tagged(c))
    ]
    replaced = [stored[c.address] for c in stale if c.address in stored]
    if replaced:
        await decision_sources.drop_edges(org, replaced, wait=True, any_state=True)
    await decision_sources.write_edges(stale)


def _copied_edge(
    edge: LineageEdge, key: MemoryKey, memory_id: str, scope: str, ids: Mapping[str, str]
) -> LineageEdge | None:
    """`edge` on the mirror's copy: its decision, scope and record ids the copy's, and
    only the quotes of versions the copy holds, besides the untagged ones. None for an
    edge that names versions the copy holds none of (one that names only a proposal):
    untagged, it, like such a quote, would read as supporting the copy's active
    version."""
    named = tagged(edge)
    if named and named.isdisjoint(ids):
        return None
    quotes = tuple(
        dataclasses.replace(q, record_id=ids[q.record_id]) if q.record_id else q
        for q in edge.quotes
        if not q.record_id or q.record_id in ids
    )
    return dataclasses.replace(
        edge,
        key=key,
        memory_id=memory_id,
        scope=scope,
        record_ids=tuple(ids[r] for r in edge.record_ids if r in ids),
        quotes=quotes,
        version=0,
        changed_at=None,
    )


async def _move_keeper(change: _Change, read: _Read, keeper: str, seen: _Seen, own: _Own) -> str:
    """The decision moved whole into the mirror as the part of `keeper`, with its memory id,
    every memory version (a writer's own edit among them) and every row a move carries
    (`decision_moves.move`), at the key that part's list origin derives, or its own key
    before every live server moves a decision there (`_keeper_key`), each link another
    decision holds to it then naming it there, and everything another document gave it taken
    off first under the review lease the move's copy holds (`_strip_others`), so nothing
    mining writes meanwhile goes with it. The other sources' documents among them, whose
    edges are gone, are then asked to be mined again (`decision_moves.mine_again`), whether
    the move is done or stopped at its copy, but not while its purge is unconfirmed, which
    would run beside what that mining places: those are counted (`_asks_skipped`), as are
    those an ask did not reach. What an earlier run's move left at a key this move does not
    go on at is removed first (`_remove_moved`). Nothing is moved beside another decision's
    rows or edges (`_keeper_key`): its edges' sort key at a document both cite would be the
    copy's, so that one hides the other under FINAL. That is `refused` while that
    decision's row stands at the key, a tombstone too. Where only its history, records or
    edges are, what a removal not confirmed or a memory retention window left with no row,
    the key is purged whole first (`_remove_moved`), and the decision is `busy` until that
    is confirmed. Nor does a new move go to a key where the decision holds no rows while a
    decision's link names that key, or while those links cannot be read
    (`decision_lineage_links.key_named`): a purge there confirmed with a holder's set not
    sent leaves such a link, which would then name this decision (`busy`). A move
    `refused` at a key another decision took since `_keeper_key` read it, before the
    move's lease, is `busy` instead, for the next run to move it to the key it reads then.
    '' or why it stopped (`busy`, `changed`, `refused`, or the move's reason)."""
    theirs: list[LineageEdge] = []
    copy_address = change.copy_address(keeper)

    async def before_copy() -> str:
        left, dropped = await _strip_others(change, read, keeper, seen)
        theirs.extend(dropped)
        return left

    to_key, left_at, why, found = await _keeper_key(change, read, keeper, own)
    if left := await _remove_moved(change, read, left_at, found):
        return left
    if why:
        return why
    if to_key not in found.held and await decision_lineage_links.key_named(
        change.org, change.mirror, to_key
    ):
        return "busy"
    moved = await decision_moves.move(
        change.org,
        read.memory_key,
        from_store=change.collection,
        to_store=change.mirror,
        to_key=to_key,
        set_keys={"scope": copy_address, "origin_item": copy_address},
        before_copy=before_copy,
    )
    if moved.left == "purging":
        _asks_skipped(change, theirs)
    else:
        missed = await decision_moves.mine_again(
            change.org, change.collection, read.memory_key, theirs
        )
        change.unasked.update(missed)
    if moved.left == "refused" and (await _keeper_key(change, read, keeper, own)).to != to_key:
        return "busy"
    return moved.left


class _KeeperKey(NamedTuple):
    """Where the keeper moves (`_keeper_key`): the key, the keys to clear first
    (`_remove_moved`), why the move may not go to the key ('' or `refused`), and what the
    mirror holds at the keys read (`_rows_at`)."""

    to: str
    left: list[str]
    why: str
    found: _AtKeys


async def _keeper_key(change: _Change, read: _Read, keeper: str, own: _Own) -> _KeeperKey:
    """The key the decision moves to as the part of `keeper` (`_move_keeper`), and the
    keys a move of it wrote at that the move does not go on at, holding rows of the
    decision's own (`_rows_at`), for the caller to remove first. The key is the
    decision's key under the part's list origin (`under_origin`), the key a mining of
    the item's copy derives, so no key of the whole collection names a decision of the
    mirror. That key disambiguated by the part's scope (`disambiguated`) instead, as
    `_target` places a copied part, while another decision holds the key (`_key_free`).
    The decision's own key until every live server moves a decision under its part's
    list origin key (`decision_gates.narrowing_keys_ready`), as an older build moves it
    (rolling-upgrade rule 1124). A move an earlier run began goes on where it wrote,
    whatever the mark, while no other decision holds that key and the decision's rows or
    edges stand at no other of those keys: at the decision's own key, as one begun
    before the mark, at the key under the list origin, or beside it. Where they stand at
    two, every one of them is cleared first and the move starts afresh: a removal takes
    the decision's rows by its memory id, its head at every key under the Postgres
    authority, so a move going on at a key it still had rows at would find there a
    history with no head (`busy`, for good). A key another decision holds too is named
    for removal (`_remove_moved`): only the decision's own edges go where that
    decision's row stands, and a key that holds what another decision left with no row
    of its own is purged whole. When the key a new move would take (the decision's own
    before the mark, else the key under the list origin while it is free, else beside
    it) is another decision's, the answer is `refused` while that decision's row stands
    there, a tombstone too, read as the move itself reads it
    (`decision_moves.extractor_heads`). Else that key is named for removal too, to be
    purged whole before the move: what other decisions left there with no row, their
    history, records or live or kept edges, which nothing else may ever remove, as a
    removal not confirmed, a memory retention window (which deletes rows and versions
    but no record or edge) or an edge a document's new copy repointed after a removal
    confirmed leave them. A decision's records with no version beside them are no write
    still running: a move writes a decision's records last, after its versions
    (`decision_moves._write_target`), and every other writer of the mirror writes a
    decision's row before its record. The purge holds the review lease of every memory
    id the key's versions and edges carry besides (a decision's record names none), so a
    removal of theirs that runs keeps the key."""
    own_key = read.memory_key
    key, beside = _move_forms(change, own_key, keeper)
    forms = list(dict.fromkeys((own_key, key, beside)))
    found = await _rows_at(change, read, forms, own)
    held = [at for at in forms if at in found.held]
    free: bool | None = None

    async def key_free() -> bool:
        nonlocal free
        if free is None:
            free = await _key_free(change, own_key, key, taken=key in found.other)
        return free

    to = None
    if len(held) == 1 and held[0] not in found.other and (held[0] != key or await key_free()):
        to = held[0]
    if to is None:
        if not await decision_gates.narrowing_keys_ready():
            to = own_key
        else:
            to = key if await key_free() else beside
    left = [at for at in held if at != to or at in found.other or len(held) > 1]
    if to not in found.other:
        return _KeeperKey(to, left, "", found)
    there = (await decision_moves.extractor_heads(change.org, change.mirror, [to])).get(to)
    if there is not None and str(there.memory_id) not in found.mine:
        return _KeeperKey(to, left, "refused", found)
    return _KeeperKey(to, [*left, to] if to not in left else left, "", found)


def _move_forms(change: _Change, memory_key: str, origin: str) -> tuple[str, str]:
    """The keys a move of the decision at `memory_key` as the part of `origin` writes at
    in the mirror after the narrowing keys mark (`_keeper_key`): the key under the part's
    list origin, and that key disambiguated by the part's scope."""
    copy_address = change.copy_address(origin)
    scope = item_scope(change.collection, change.mirror, copy_address, copy_address)
    key = under_origin(memory_key, scope.list_origin)
    return key, disambiguated(key, scope)


async def _key_free(change: _Change, own: str, key: str, *, taken: bool) -> bool:
    """Whether no decision but the one at `own` holds `key`: none in the mirror by its rows
    or its edges (`taken` says whether one does, `_rows_at`), as the decision the mirror
    mined from the item's copy may, and none in the collection, as a per-item decision a
    widening moved there may."""
    if taken:
        return False
    if key == own:
        return True
    with own_write_reads():
        there = await active_record(
            change.org, change.collection, SCHEMA_NAME, key, ch=get_client()
        )
    return there is None


class _AtKeys(NamedTuple):
    """What the mirror holds at some keys (`_rows_at`): the keys holding rows or edges of
    the decision's own, those holding another decision's (key -> the memory ids its rows and
    edges there carry, none for its records alone: a decision's record names no memory id),
    the memory ids the collection's key held, the decision's own, and every memory id each
    key's versions and live or kept edges carry, whoever's."""

    held: set[str]
    other: dict[str, set[str]]
    mine: set[str]
    every: dict[str, set[str]]


async def _rows_at(change: _Change, read: _Read, keys: Collection[str], own: _Own) -> _AtKeys:
    """Of `keys`, those at which the mirror holds rows of the decision's own, and those at
    which it holds rows of another decision: a memory id or a record id there that the
    collection's key holds (`own`), or one it does not (`purge_store.incarnations`,
    `purge_store.record_ids`, and under Postgres the authority's heads there, which
    ClickHouse may not hold yet), and a live or kept edge there under a memory id the
    collection's key holds, or one it does not. Such an edge with no row beside it is
    what a removal whose rows went leaves until its edges are written `deleted`: another
    decision's keeps its key from this one, whose copied edges would share their sort key
    at a document both cite, and one under FINAL would hide the other. As
    `decision_moves` finds a move's strays (`_strays`)."""
    org, mirror = change.org, change.mirror
    at = sorted(set(keys))
    ids, recs = await asyncio.gather(
        _ids_at(change, at),
        purge_store.record_ids(org, mirror, at),
    )
    with decision_reads(), own_write_reads():
        edges = await decision_sources.edges_of_decisions(
            org, [extractor_key(mirror, k) for k in at]
        )
    mine, ours = own.ids, own.records
    supporting = {
        key[4]: {str(e.memory_id) for e in of_key if e.state in SUPPORTING_STATES}
        for key, of_key in edges.items()
    }
    held = {k for k in at if ids.get(k, set()) & mine or recs.get(k, set()) & ours}
    held |= {k for k, of_key in supporting.items() if of_key & mine}
    every = {k: ids.get(k, set()) | supporting.get(k, set()) for k in at}
    other: dict[str, set[str]] = {}
    for k in at:
        if (theirs := every[k] - mine) or recs.get(k, set()) - ours:
            other[k] = theirs
    return _AtKeys(held, other, mine, every)


async def _ids_at(change: _Change, at: Sequence[str]) -> dict[str, set[str]]:
    """The memory ids the mirror's versions at each of `at` carry, in any version or state
    (`purge_store.incarnations`), and under Postgres those of the extractor's heads the
    authority holds there, which ClickHouse may not hold yet."""
    org, mirror = change.org, change.mirror
    ids = await purge_store.incarnations(org, mirror, at)
    if pg.enabled():
        for agent, user_id, session_id, k, _, memory_id, _ in await pg_memory.identities_at_keys(
            org, mirror, at
        ):
            if (agent, user_id, session_id) == purge_store.EXTRACTOR:
                ids.setdefault(k, set()).add(memory_id)
    return ids


async def _remove_moved(change: _Change, read: _Read, keys: Collection[str], found: _AtKeys) -> str:
    """Clear each of `keys` in the mirror, `found` saying what it holds (`_rows_at`). A key
    that holds what other decisions left with no row of theirs is purged whole
    (`decision_moves.purge_left`), what the decision's own earlier move left there with
    it: under the review lease of every memory id there, each link to the key dropped,
    and only while it holds no head but the copy that move made. Any other key loses what
    a move of the decision whole left there, a move that stopped before the collection's
    purge, its copy's removal not confirmed (`decision_moves.remove_moved`), whose purge
    names the decision in the collection again in each link to the key: never at a key of
    another decision's leftovers, whose links' holders would then name this decision.
    Where another decision's row stands, only the decision's own edges there go. A change
    request filed on a copy since the stamp the move stored is carried to the collection
    with it, by a whole purge and a removal alike. Each key's carry takes the requests of
    every id of the decision (`found.mine`), not only those the key holds, so a raise one
    key's carry makes stands for each id a later key counts from it. The stamp is read
    once before any key is cleared (`decision_moves.copies_of`), passed to each, whose
    carries raise it in place, and deleted here alone, once every key is clear: a removal
    leaves it stored, so each key after it, or one left `busy` for a later run, carries
    with it. With no key to clear it neither reads nor deletes the stamp, so a move going
    on at the copy an earlier move landed keeps it (`decision_moves._move_stamps`). '' once
    none is left; `busy` while one is, or `refused` for one a write made at its key since
    keeps."""
    if not keys:
        return ""
    org = change.org
    copies = await decision_moves.copies_of(
        org, read.memory_key, str(read.head.memory_id), found.mine, from_store=change.collection
    )
    for at in sorted(keys):
        if at in found.other:
            there = (await decision_moves.extractor_heads(org, change.mirror, [at])).get(at)
            if there is None or str(there.memory_id) in found.mine:
                left = await decision_moves.purge_left(
                    org, change.mirror, at, found.every[at], copy=copies
                )
                if left:
                    return left
                continue
        left = await decision_moves.remove_moved(org, copies, to_store=change.mirror, to_key=at)
        if left:
            return left
    await decision_moves.drop_move_stamp(org, copies)
    return ""


async def _moves_left(change: _Change, read: _Read, keeper: str | None, own: _Own) -> str:
    """Remove what a move of the decision whole that an earlier run began left in the
    mirror at a key no move of this run goes on at (`_remove_moved`): the decision's own
    key, the keys under each part's list origin (`_move_forms`) and every other key of the
    mirror that holds the decision's ids (`_keys_moved_to`), one under the list origin of
    a part that left the plan since, whose item is gone or no longer supports it, among
    them. The keeper's keys, which `_keeper_key` reads, are kept while no other key holds
    the decision's rows or edges: a removal takes the decision's rows by its memory id,
    under the Postgres authority its head at every key, so a move going on at a key while
    another is removed would find there a history with no head. So a run that copies a
    part never leaves rows of the decision in the mirror under its memory id, wherever the
    run that began the move wrote, before or after the narrowing keys mark. '' or why the
    decision is left (`busy`, `refused`)."""
    own_key = read.memory_key
    keys = {own_key, *await _keys_moved_to(change, own)}
    for part in read.plan.parts:
        keys.update(_move_forms(change, own_key, part.origin))
    found = await _rows_at(change, read, keys, own)
    kept: set[str] = set()
    if keeper is not None and len(found.held) == 1:
        kept = {own_key, *_move_forms(change, own_key, keeper)}
    if not (left := found.held - kept):
        return ""
    return await _remove_moved(change, read, left, found)


class _Own(NamedTuple):
    """The ids of the collection's decision: every memory id its key held, in any version
    or state, its head's among them, and its record ids (`_own`)."""

    ids: set[str]
    records: set[str]


async def _own(change: _Change, read: _Read) -> _Own:
    """The ids of the decision `read` in the collection (`purge_store.incarnations`,
    `purge_store.record_ids`): a move of it whole keeps both wherever it writes, and every
    other write draws its own."""
    org, key = change.org, read.memory_key
    ids, recs = await asyncio.gather(
        purge_store.incarnations(org, change.collection, [key]),
        purge_store.record_ids(org, change.collection, [key]),
    )
    return _Own(ids.get(key, set()) | {str(read.head.memory_id)}, recs.get(key, set()))


async def _keys_moved_to(change: _Change, own: _Own) -> set[str]:
    """The mirror's keys that hold one of the decision's memory ids or record ids
    (`own`), in any version or state, or a live or kept edge under such a memory id
    (`store.keys_of_ids`), and under Postgres those the authority holds a head of such an
    id at, which ClickHouse may not hold yet (`pg_memory.head_keys_by_ids`): wherever a
    move of the decision whole wrote, a key no part of this run's plan derives included."""
    with decision_reads(), own_write_reads():
        keys = await store.keys_of_ids(change.org, change.mirror, own.ids, own.records)
    if pg.enabled():
        heads = await pg_memory.head_keys_by_ids(change.org, change.mirror, sorted(own.ids))
        keys |= {k for at in heads.values() for k in at}
    return keys


def _asks_skipped(change: _Change, edges: Sequence[LineageEdge]) -> None:
    """Count into the run (`Narrowed.unasked`) the documents of the live edges of `edges`,
    the other sources' that a narrowing took off a decision, left unasked to be mined
    again since its purge is not confirmed: a mining beside that purge could write over
    the row it deletes, and a later run may hold their edges no more (the keeper's move
    dropped them, or the purge landed since and took them), so the decision may come back
    only at each one's next change, as for an ask not sent (`decision_moves.mine_again`).
    Counted, not logged: the run is private work, whose log lines are dropped, and a line
    would name the documents."""
    change.unasked.update(e.address for e in edges if e.state == "live")


async def _strip_others(
    change: _Change, read: _Read, keeper: str, seen: _Seen
) -> tuple[str, list[LineageEdge]]:
    """Under the decision's review lease, the decision read again unchanged (`_unchanged`)
    with still no version to stay, and, from that read, every proposal a document outside
    the part of `keeper` stated deleted, then every own edge at such a document dropped,
    in any state (the other parts', whose copies went to their own decisions, another
    source's, and one of the source's documents that supports no version). The drop is
    the last write: a delete that fails leaves every edge for the next run, and edges once
    dropped always reach the caller, which asks their documents to be mined again. ('',
    the other sources' edges dropped), or (`changed`, [])."""
    org, key = change.org, extractor_key(change.collection, read.memory_key)
    fresh = await _unchanged(change, read, seen)
    if fresh is None:
        return "changed", []
    q = await _queueing(change, fresh)
    if len(_leaving(fresh.plan, q)) < len(fresh.plan.versions):
        return "changed", []
    held = {e.address for e in _part(fresh.plan, keeper).edges}
    others = [e for e in fresh.edges if e.address not in held and e.state != "deleted"]
    stated = [
        v.version_id
        for v in fresh.versions
        if v.proposal and any(e.address not in held for e in v.edges)
    ]
    if stated:
        await purge_store.delete_proposals(org, key, stated)
    if others:
        await decision_sources.drop_edges(org, others, wait=True, any_state=True)
    return "", [e for e in others if e.address not in fresh.items]


async def _unchanged(change: _Change, read: _Read, seen: _Seen) -> _Read | None:
    """`read` read again, under the decision's review lease, or None when the decision
    changed since its copies were made: its head version or review records (`seen`), or
    its split."""
    now = await decision_review.reviewed_state(
        change.org, change.collection, str(read.head.memory_id)
    )
    if now != seen:
        return None
    key = extractor_key(change.collection, read.memory_key)
    with decision_reads(), own_write_reads():
        edges = (await decision_sources.edges_of_decisions(change.org, [key])).get(key, [])
    found = Found(read.head, own_edges(str(read.head.memory_id), edges))
    fresh = (
        await _read(change.org, change.collection, change.source_name, {read.memory_key: found})
    ).get(read.memory_key)
    if fresh is None or (fresh.plan.versions, fresh.plan.parts) != (
        read.plan.versions,
        read.plan.parts,
    ):
        return None
    return fresh


async def _purge_whole(change: _Change, read: _Read, seen: _Seen) -> str:
    """The collection's decision purged once every part is copied, under its review lease,
    read again there unchanged (`_unchanged`) with still no version to stay, and the
    documents of the other sources whose edges the purge took asked to be mined again
    (`decision_moves.mine_again`) as soon as it is confirmed, before the rows the change
    queued end, so no later raise skips the ask, each one it did not reach counted;
    counted instead for a purge not confirmed (`_asks_skipped`). '' or why it was left
    (`busy`, `changed`, or `purging` for a purge that was not confirmed)."""
    org, key = change.org, extractor_key(change.collection, read.memory_key)
    try:
        async with decision_review.review_lease(org, str(read.head.memory_id)):
            fresh = await _unchanged(change, read, seen)
            if fresh is None:
                return "changed"
            q = await _queueing(change, fresh)
            if len(_leaving(fresh.plan, q)) < len(fresh.plan.versions):
                return "changed"
            confirmed = await decision_moves.purge_moved(
                org, change.collection, {read.memory_key: read.head}
            )
            theirs = [e for e in fresh.edges if e.address not in fresh.items]
            if read.memory_key not in confirmed:
                _asks_skipped(change, theirs)
                return "purging"
            missed = await decision_moves.mine_again(
                org, change.collection, read.memory_key, theirs
            )
            change.unasked.update(missed)
            if q is not None:
                await decision_rederive.purged_whole(org, key, q, CAUSE, head=read.head)
    except OverloadedError:
        return "busy"
    return ""


async def _settle(change: _Change, read: _Read, seen: _Seen) -> tuple[str, frozenset[str]]:
    """The collection's side of a split, under the decision's review lease, read again
    there unchanged (`_unchanged`): each version a source of the collection states again is
    queued for it (`decision_rederive.queue`, its room under the change's cap judged one
    decision at a time, `_Change.queueing`), each other version that leaves is purged,
    the mirror holding its copy, and the items' edges are dropped (`narrowing_plan`), with
    another source's edge that supports only versions that leave, whose document is then
    asked to be mined again (`decision_moves.mine_again`), as a whole purge asks, each one
    an ask did not reach counted. ('', the versions that stay), else (why it was left,
    ()): `busy`, or `changed`, which a decision none of whose versions would stay any more
    is too."""
    org, key = change.org, extractor_key(change.collection, read.memory_key)
    try:
        async with decision_review.review_lease(org, str(read.head.memory_id)):
            fresh = await _unchanged(change, read, seen)
            if fresh is None:
                return "changed", frozenset()
            async with change.queueing:
                q = await _queueing(change, fresh)
                leaving_ids = _leaving(fresh.plan, q)
                staying = frozenset(v.record_id for v in fresh.plan.versions) - leaving_ids
                if not staying:
                    return "changed", frozenset()
                plan = narrowing_plan(
                    fresh.versions,
                    fresh.edges,
                    fresh.items,
                    moved=leaving_ids,
                    rederived=dict(q.sources) if q is not None else {},
                    cause=CAUSE,
                    row_tags=fresh.head.tags or (),
                )
                if q is not None and plan.rederived:
                    held = {v.version_id: v.memory_versions for v in fresh.versions}
                    await decision_rederive.queue(org, key, plan, q, CAUSE, held=held)
            await decision_purge.settle_versions(org, key, plan, row=fresh.head)
            await decision_purge.purge_versions(org, key, plan)
            if q is not None:
                await decision_rederive.after_purge(org, key, q, CAUSE, utc_now(), head=fresh.head)
            if plan.dropped:
                await decision_sources.drop_edges(
                    org, list(plan.dropped), wait=True, any_state=True
                )
                theirs = [e for e in plan.dropped if e.address not in fresh.items]
                missed = await decision_moves.mine_again(
                    org, change.collection, read.memory_key, theirs
                )
                change.unasked.update(missed)
    except OverloadedError:
        return "busy", frozenset()
    except PreconditionFailedError:
        return "changed", frozenset()
    await _links(org, change.collection, read.memory_key)
    return "", staying


async def _links(org: str, namespace: str, memory_key: str) -> None:
    """The decision's lineage link set sent again without the links of the edges it
    dropped."""
    try:
        await decision_lineage_links.assert_set(org, namespace, memory_key, erase=True)
    except Exception as e:  # noqa: BLE001 — the links follow the decision's next lineage event
        log.warning(
            "decision %s/%s: lineage links left to its next event: %s", namespace, memory_key, e
        )


async def _join(
    change: _Change, read: _Read, part: Part, fork_key: str, staying: Collection[str]
) -> None:
    """Join the mirror's copy of `part` and the collection's decision, whose versions
    `staying` stay: the copy `restates` the collection's when its latest version stays
    there, else the later-said of the two `revises` the other."""
    by_id = {v.version_id: v for v in read.versions if not v.proposal}
    latest = part.record_ids[-1]
    try:
        if latest in staying:
            await decision_lineage_links.link_scope(
                change.org,
                change.mirror,
                fork_key,
                ScopeLink("restates", decision_address(change.collection, read.memory_key)),
            )
        elif _latest(by_id, {latest, *staying}) == latest:
            await decision_lineage_links.link_scope(
                change.org,
                change.mirror,
                fork_key,
                ScopeLink("revises", decision_address(change.collection, read.memory_key)),
            )
        else:
            await decision_lineage_links.link_scope(
                change.org,
                change.collection,
                read.memory_key,
                ScopeLink("revises", decision_address(change.mirror, fork_key)),
            )
    except Exception as e:  # noqa: BLE001 — the link follows the decisions' next lineage event
        log.warning("decision %s/%s: link left: %s", change.mirror, fork_key, e)


def _latest(by_id: Mapping[str, VersionRead], ids: Collection[str]) -> str | None:
    """Of `ids`, the version said last, as the version order reads it."""
    order = oldest_first(
        [VersionStamp(r, by_id[r].said_at, by_id[r].ingested_at) for r in ids if r in by_id]
    )
    return order[-1].record_id if order else None


__all__ = [
    "CAUSE",
    "FINAL_REASONS",
    "LEASE_TTL_S",
    "NAMED_REASONS",
    "UNRECORDED",
    "Affected",
    "Narrowed",
    "narrow",
    "preview",
]
