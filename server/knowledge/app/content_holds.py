"""Legal holds on content namespaces
(docs/architecture/legal-holds.md#holds-on-content-shards). Postgres mode only: a content
namespace has a directory row only under the Postgres authority, and ClickHouse-only and
Loom Lite never import this module.

A content namespace's holds are those of the namespace that owns it: its own, its derived
shadow's target's, or for a mirror its parent's source targets alone (`read_on`). They are
read from the Postgres record of the holds; one that does not parse, or more than a
namespace may hold, holds everything (`HoldsUnreadableError`).

Before any source key of a namespace is deleted, the step that deletes it, holding every
writer lease of the namespace:

1. writes each `held_keys` row a document target lacks, the version's document key
   re-wrapped under the hold's key, through the namespace's writer under those leases, so
   it reaches the batch log a restore replays, and reads them back (`write_held_keys`);
2. in the Postgres transaction that deletes the keys, re-wraps under each hold's key every
   source key that seals a version a source or repository target names (`rewrap`), after it
   read the holds again;
3. then ends with an `erased` head every version whose sealing key is gone and that no
   active hold keeps, one statement per writer bucket, and marks the namespace for the
   recount (`apply_rule`).

Steps 1 and 3 reach the source copy of the namespace's flipped move too, until its drop
(docs/architecture/content-shards.md#moving-a-namespace).

The release leg (`release_holds`, from the source governance worker) applies the rule again
for each hold let go, then deletes its key and the source keys under it; the erasures a hold
kept a document from, whose waits name their scope (`SHARD_SCOPES`), run once no active hold
names it (`content_erasure.finish_waits`). A wait's rows go 90 days after its done row
(`forget_done_waits`). The batch logs carry no head the rule writes, so a content restore
applies it again to each namespace it brings back that holds or held a hold
(`rule_after_restore`).
"""

from __future__ import annotations

import logging
import secrets
import time
import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final
from uuid import UUID

from server.core import content_directory, content_placement, leases, org_registry, pg
from server.core.ch_errors import is_throw_if_refusal
from server.core.content_directory import Entry, ShardRange
from server.core.errors import BackendUnavailableError, HoldsUnreadableError
from server.core.listed_names import quoted_name
from server.core.logging_config import log_value
from server.core.ttl_cache import TtlCache
from server.erasure.app.label_reach import WAIT_SCOPE
from server.erasure.domain.held_scope import DERIVED_ERASE, DERIVED_SCRUB, SPEAKER_SCOPES
from server.knowledge.app import content_writer
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import content_seal
from server.knowledge.domain.content_holds import (
    NO_HOLDS,
    ShardHolds,
    bucket_params,
    rule_statement,
    shard_holds,
)
from server.knowledge.domain.legal_holds import (
    EMPTY,
    MAX_ACTIVE_HOLDS,
    HeldSet,
    HoldsUnreadable,
    held_set_in,
    hold_from_row,
)
from server.knowledge.store import content_moves, hold_keys, pg_legal_holds, source_keys
from server.knowledge.store import shard_holds as store
from server.knowledge.store.content_postings import mark_recount
from server.knowledge.store.hold_keys import KeptKey
from server.knowledge.store.legal_holds import hold_owners
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

# The lease kinds this module takes (the fault gate's census): the writer leases of a
# namespace whose rule the release leg applies.
LEASE_KINDS: Final = ("content-writer",)
# The hold rule's guard where it needs none: a restore's own inserts.
UNGUARDED: Final = "1"


@dataclass(frozen=True)
class Holds:
    """The active holds a content namespace's documents are kept by: those of `owner`, their
    numbers, their targets as the namespace's shard statements bind them, and as the
    writer's hold check reads them (`held`)."""

    owner: str
    numbers: tuple[int, ...] = ()
    shard: ShardHolds = NO_HOLDS
    held: HeldSet = EMPTY

    def any(self) -> bool:
        return not self.shard.empty()


def unreadable(namespace: str) -> HoldsUnreadableError:
    return HoldsUnreadableError(
        f"the legal holds of content namespace {quoted_name(namespace)} could not be read: "
        "every document of it is held until they are"
    )


async def owner_of(entry: Entry) -> str:
    """The namespace whose holds keep `entry`'s documents: a shadow's target, a mirror's
    namespace, or the namespace itself. A placement on it writes under its claim."""
    owners = await hold_owners(entry.org, [entry.namespace])
    return owners.get(entry.namespace, entry.namespace)


async def read_on(conn: Any, entry: Entry, owner: str) -> Holds:
    """`owner`'s active holds, read on `conn`, as they keep `entry`'s documents: in a mirror
    their source targets alone. HoldsUnreadableError when one does not parse or there are
    more than a namespace may hold."""
    rows = (await pg_legal_holds.active_rows_in(conn, entry.org, [owner])).get(owner, [])
    try:
        if len(rows) > MAX_ACTIVE_HOLDS:
            raise HoldsUnreadable("more active holds than a namespace may hold")
        holds = [hold_from_row(r) for r in rows]
    except HoldsUnreadable as e:
        raise unreadable(entry.namespace) from e
    held = held_set_in(entry.namespace, holds)
    return Holds(owner, tuple(h.hold_no for h in holds), shard_holds(held), held)


async def read(entry: Entry) -> Holds:
    """`read_on` on a connection of its own; HoldsUnreadableError when Postgres fails."""
    owner = await owner_of(entry)
    try:
        async with pg.connection() as conn:
            return await read_on(conn, entry, owner)
    except HoldsUnreadableError:
        raise
    except Exception as e:
        raise unreadable(entry.namespace) from e


# -- step 1: the held_keys rows a document target lacks ----------------------------------


def held_key_row(
    entry: Entry, doc_key: bytes, content_version: int, hold_no: int, wrapped: bytes
) -> dict[str, Any]:
    return {
        "org_id": entry.org_id,
        "ns_id": entry.ns_id,
        "doc_key": doc_key,
        "content_version": content_version,
        "hold_no": hold_no,
        "wrapped_key": wrapped,
        "org": entry.org,
        "namespace": entry.namespace,
    }


async def write_held_keys(entry: Entry, holds: Holds, held: Sequence[leases.RowLease]) -> int:
    """Write the `held_keys` row of each version a document target of `holds` names that
    lacks one, read on the shard that holds each document's bucket (`Entry.shard_of`), as
    the rule and the kept source keys are read by bucket: a split's source copy keeps the
    moved buckets' rows as they were at the flip. Each row is the version's document key
    re-wrapped under the hold's key, made where the hold has none. The rows go through the
    namespace's writer under the step's writer leases `held`
    (`content_writer.write_as_operation`), so they reach the batch log a restore replays;
    then they are read back under sequential consistency: BackendUnavailableError when one
    is refused or missing, so no key is deleted. The writer sends them on the source copy of
    the namespace's flipped move too, until its drop, ahead of the namespace's own
    (`content_writer._send_to_source_copies`), so that copy lacks none the namespace's
    shards hold when the rule runs there. A version whose source key no hold keeps gets no
    row, and the rule erases it. The rows written."""
    if not holds.shard.doc_holds:
        return 0
    async with pg.transaction() as conn:
        await hold_keys.make(conn, entry.org, [(holds.owner, n) for n in holds.shard.doc_holds])
    rows = await lacking_rows(entry, holds)
    if not rows:
        return 0
    carries = [
        cb.Entry(uri, cb.Op.CARRY, content_version=version, rows={"held_keys": tuple(found)})
        for (uri, version), found in sorted(rows.items())
    ]
    written = [r for found in rows.values() for r in found]
    if any(await content_writer.write_as_operation(entry, held, carries)):
        raise _not_taken()
    await _read_back(entry, written)
    return len(written)


async def lacking_rows(entry: Entry, holds: Holds) -> dict[tuple[str, int], list[dict[str, Any]]]:
    """The `held_keys` row of each version a document target of `holds` names that lacks
    one, by (source_uri, content_version), each read on the shard that holds its document's
    bucket: the version's document key re-wrapped under the hold's key. A caller makes the
    holds' keys before it calls this: a hold with no key gets no row, as one released since
    the read gets none. A version whose source key no hold keeps gets no row either."""
    if not holds.shard.doc_holds:
        return {}
    by_shard: dict[int, set[bytes]] = {}
    for doc_key, _ in holds.shard.docs:
        by_shard.setdefault(entry.shard_of(doc_key), set()).add(doc_key)
    lacking: list[store.Lacking] = []
    for shard_id, doc_keys in sorted(by_shard.items()):
        c = await content_directory.writer_client(shard_id)
        mine = holds.shard.of_docs(doc_keys)
        lacking += await store.lacking(c, entry.org_id, entry.ns_id, mine)
    return await _held_key_rows(entry, holds.owner, lacking) if lacking else {}


def _not_taken() -> BackendUnavailableError:
    return BackendUnavailableError(
        "a content shard did not take a legal hold's kept keys: the step runs again",
        reason="held_keys",
        retry_after_s=1,
    )


async def _held_key_rows(
    entry: Entry, owner: str, lacking: Sequence[store.Lacking]
) -> dict[tuple[str, int], list[dict[str, Any]]]:
    """The `held_keys` rows of `lacking`, by (source_uri, content_version): each version's
    document key, opened under its source key (stored, or kept by a hold), wrapped under its
    hold's key. A version whose source key is read by neither keeps no row: no hold keeps
    it."""
    refs = {(entry.namespace, r.source_id, r.key_no) for r in lacking}
    async with pg.connection() as conn:
        sources = await source_keys.read_keys(conn, entry.org, refs)
        keys = await hold_keys.unwrapped(conn, entry.org, owner, {r.hold_no for r in lacking})
    rows: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for r in lacking:
        source, hold = sources.get((entry.namespace, r.source_id, r.key_no)), keys.get(r.hold_no)
        if source is None or hold is None:
            continue
        document = content_seal.unwrap(content_seal.subkeys(source)[0], r.wrapped_key)
        wrapped = content_seal.wrap(content_seal.hold_wrap_key(hold), document)
        row = held_key_row(entry, r.doc_key, r.content_version, r.hold_no, wrapped)
        rows.setdefault((r.source_uri, r.content_version), []).append(row)
    return rows


async def _read_back(entry: Entry, rows: Sequence[Mapping[str, Any]]) -> None:
    """Read `rows`, `held_keys` rows just written, back from their shards under sequential
    consistency: BackendUnavailableError when one is missing."""
    by_shard: dict[int, list[Mapping[str, Any]]] = {}
    for r in rows:
        by_shard.setdefault(entry.shard_of(r["doc_key"]), []).append(r)
    for shard_id, written in sorted(by_shard.items()):
        c = await content_directory.writer_client(shard_id)
        found = await store.held_keys(
            c,
            entry.org_id,
            entry.ns_id,
            [(r["doc_key"], r["content_version"]) for r in written],
            {r["hold_no"] for r in written},
        )
        versions = ((r["hold_no"], (r["doc_key"], r["content_version"])) for r in written)
        if any(hold not in found.get(version, {}) for hold, version in versions):
            raise _not_taken()


# -- step 2: the source keys the holds keep ----------------------------------------------


async def kept_source_keys(entry: Entry, holds: Holds) -> list[KeptKey]:
    """Each (hold, source key) pair a source or repository target of `holds` keeps on
    `entry`'s shards, read one writer bucket at a time: the hold re-wraps the key that seals
    a version it names."""
    kept: set[KeptKey] = set()
    for shard_id in entry.shard_ids():
        c = await content_directory.writer_client(shard_id)
        for bucket in entry.buckets_on(shard_id):
            for source_id, key_no, hold_no in await store.source_keys(
                c, entry.org_id, entry.ns_id, holds.shard, bucket, entry.writer_buckets
            ):
                kept.add((holds.owner, hold_no, entry.namespace, source_id, key_no))
    return sorted(kept)


async def rewrap(conn: Any, entry: Entry, holds: Holds, kept: Sequence[KeptKey]) -> int:
    """In the key transaction `conn`, before it deletes `entry`'s source keys: each hold of
    `holds` with a source or repository target given a key where it has none, and each pair
    of `kept` re-wrapped under its hold's key. The rows written."""
    if not holds.shard.key_holds:
        return 0
    await hold_keys.make(conn, entry.org, [(holds.owner, n) for n in holds.shard.key_holds])
    return await hold_keys.rewrap(conn, entry.org, kept)


# -- step 3: the hold rule ---------------------------------------------------------------


async def apply_rule(entry: Entry, holds: Holds) -> int:
    """The hold rule on every writer bucket of `entry`: an `erased` head for each version
    whose sealing key is gone and that no active hold of `holds` keeps, then the recount
    mark of each shard, since the heads carry no count correction. The source copy of the
    namespace's flipped move takes the rule too until its drop (`_rule_on_source_copy`).
    The caller holds every writer lease of the namespace. The heads written."""
    sql, params = await _rule(entry, holds, content_placement.head_guard(entry, erasure=True))
    written = 0
    for shard_id in entry.shard_ids():
        c = await content_directory.writer_client(shard_id)
        for bucket in entry.buckets_on(shard_id):
            bounds = bucket_params(bucket, entry.writer_buckets)
            written += await store.apply_rule(c, sql, {**params, **bounds})
        await mark_recount(
            c, org_id=entry.org_id, ns_id=entry.ns_id, org=entry.org, namespace=entry.namespace
        )
    for moved in await content_moves.draining(entry.org, entry.namespace, entry.ns_id):
        written += await _rule_on_source_copy(entry, moved, sql, params)
    return written


async def _rule_on_source_copy(
    entry: Entry, moved: ShardRange, sql: str, params: dict[str, Any]
) -> int:
    """The hold rule `sql` on each writer bucket of the source copy of `entry`'s flipped
    move, the buckets `moved` names, as on the namespace's shards: the copy holds the step's
    kept keys (`write_held_keys`), and it serves them again if a restore of the target sets
    them back. A copy whose guard refuses the rule because its drop began is left
    (`content_writer.refuse_unless_drop_began`), and the recount mark goes only where a head
    went, so none lands on a copy being dropped. The heads written."""
    c = await content_directory.writer_client(moved.shard)
    written = 0
    try:
        for bucket in range(moved.first, moved.last + 1):
            bounds = bucket_params(bucket, entry.writer_buckets)
            written += await store.apply_rule(c, sql, {**params, **bounds})
    except Exception as e:
        if is_throw_if_refusal(e, content_placement.GUARD_MESSAGE):
            await content_writer.refuse_unless_drop_began(c, entry, moved.shard)
            return written
        raise
    if written:
        await mark_recount(
            c, org_id=entry.org_id, ns_id=entry.ns_id, org=entry.org, namespace=entry.namespace
        )
    return written


async def rule_after_restore(c: Any, entry: Entry, buckets: Sequence[int]) -> int:
    """The hold rule on `buckets` of `entry`, on the shard behind `c`, once a content
    restore replayed them there: the batch logs carry no head the rule wrote, so a backup
    taken before a namespace step under a hold, or before a release, would serve the
    versions it ended again. Only for a namespace whose holds' owner has a hold record,
    active or released, since the rule wrote nothing anywhere else; with no placement
    guard, as the restore's other inserts, since its fence keeps every writer out. Holds
    that cannot be read raise, and the restore runs again. The heads written."""
    owner = await owner_of(entry)
    async with pg.connection() as conn:
        if not await pg_legal_holds.any_on(conn, entry.org, owner):
            return 0
        holds = await read_on(conn, entry, owner)
    sql, params = await _rule(entry, holds, UNGUARDED)
    written = 0
    for bucket in buckets:
        bounds = bucket_params(bucket, entry.writer_buckets)
        written += await store.apply_rule(c, sql, {**params, **bounds})
    return written


async def _rule(entry: Entry, holds: Holds, guard: str) -> tuple[str, dict[str, Any]]:
    """The hold rule of `entry` under `guard` and all its parameters except the bucket's
    range (`bucket_params`), from one read of its live source keys and the source keys
    `holds` keep."""
    async with pg.connection() as conn:
        live = await source_keys.live_keys(conn, entry.org, entry.namespace)
        kept = await hold_keys.kept_keys(
            conn, entry.org, entry.namespace, holds.owner, sorted(holds.shard.key_holds)
        )
    pairs = [(s, k, h) for h, s, k in kept]
    return rule_statement(guard, entry.org_id, entry.ns_id, holds.shard, live, pairs)


# -- an erasure's skips ------------------------------------------------------------------

# The erasure scopes whose waits a shard runs on the release
# (`content_erasure.finish_waits`): a user's by the user step, a speaker erasure's by its
# release on the shard (`speaker_saga.release_on_shard`, `release_ends_on_shard`), and a
# namespace's, a list's and a label reach's by the end of the versions its row names.
USER_SCOPE: Final = "user_id"
SHARD_SCOPES: Final = (
    frozenset({USER_SCOPE, "namespace", "namespace_list", WAIT_SCOPE}) | SPEAKER_SCOPES
)


async def erasures_waiting(org: str, erasure_ids: Collection[str]) -> set[str]:
    """The ids among `erasure_ids` with a wait not done in one of `org`'s namespaces on
    content shards, of any scope but a speaker erasure's derived documents, which keep no
    erasure waiting on the cell either (`hold_waits.DERIVED_SCOPES`)."""
    entries = [e for e in await content_directory.org_entries(org) if e.state != "dropping"]
    if not entries or not erasure_ids:
        return set()
    ns_ids = [e.ns_id for e in entries]
    erasures = [erasure_id(e) for e in erasure_ids]
    found: set[str] = set()
    for shard_id in sorted({s for e in entries for s in e.shard_ids()}):
        c = await content_directory.writer_client(shard_id)
        waiting = await store.erasures_waiting(
            c, entries[0].org_id, ns_ids, erasures, apart=(DERIVED_ERASE, DERIVED_SCRUB)
        )
        found |= {str(u) for u in waiting}
    return found


@dataclass(frozen=True)
class ShardWait:
    """A document of the content namespace `namespace` the erasure `erasure_id` waited on,
    by its shard key `doc_key`: still waiting, on rows naming the holds `holds`, or done."""

    namespace: str
    erasure_id: str
    doc_key: bytes
    waiting: bool
    holds: tuple[int, ...]


async def erasure_waits(
    org: str, erasure_ids: Collection[str], *, derived: bool
) -> list[ShardWait]:
    """Each document each of `erasure_ids` waited on in `org`'s namespaces on content shards,
    any state: with `derived` a speaker erasure's derived documents erased whole
    (`DERIVED_ERASE`), which its receipt counts as it counts the cell's
    (`speaker_derived.status_fields`), else those of every scope but a derived document's,
    which `erasure.status` and `erasure.list` count their hold fields from. Each shard
    answers for the documents it owns."""
    entries = [e for e in await content_directory.org_entries(org) if e.state != "dropping"]
    if not entries or not erasure_ids:
        return []
    erasures = {erasure_id(e): e for e in erasure_ids}
    scopes = (DERIVED_ERASE,) if derived else (DERIVED_ERASE, DERIVED_SCRUB)
    out: list[ShardWait] = []
    for shard_id, on in content_directory.on_shards(entries).items():
        c = await content_directory.writer_client(shard_id)
        names = {e.ns_id: e.namespace for e in on}
        for w in await store.erasure_waits(
            c,
            on[0].org_id,
            names,
            erasures,
            scopes=scopes,
            within=derived,
            owned=content_directory.owned_keys(on, shard_id),
        ):
            out.append(
                ShardWait(names[w.ns_id], erasures[w.erasure], w.doc_key, w.waiting, w.holds)
            )
    return out


async def holds_waiting(org: str, namespaces: Collection[str]) -> list[tuple[str, int, str, bytes]]:
    """(namespace, hold number, erasure id, doc_key) of each wait still waiting in those of
    `namespaces` on content shards, of any scope: the documents each hold keeps from each
    erasure there, as a hold's own view counts them. Each shard answers for the documents
    it owns."""
    entries = [
        e
        for e in await content_directory.org_entries(org, sorted(namespaces))
        if e.state != "dropping"
    ]
    out: list[tuple[str, int, str, bytes]] = []
    for shard_id, on in content_directory.on_shards(entries).items():
        c = await content_directory.writer_client(shard_id)
        names = {e.ns_id: e.namespace for e in on}
        owned = content_directory.owned_keys(on, shard_id)
        for ns_id, hold, erasure, doc_key in await store.holds_waiting(
            c, on[0].org_id, names, owned
        ):
            out.append((names[ns_id], hold, str(erasure), doc_key))
    return out


async def released(
    org: str, erasure: str, scopes: Collection[str], namespaces: Collection[str] | None
) -> dict[str, set[bytes]]:
    """namespace -> the doc_key of each document of those of `namespaces` (every one of
    `org`'s with None) on content shards whose every wait of the erasure `erasure` of one of
    `scopes` is done there: those whose hold's release ran on its shard. Each shard answers
    for the documents it owns."""
    asked = sorted(namespaces) if namespaces is not None else None
    entries = [e for e in await content_directory.org_entries(org, asked) if e.state != "dropping"]
    out: dict[str, set[bytes]] = {}
    for shard_id, on in content_directory.on_shards(entries).items():
        c = await content_directory.writer_client(shard_id)
        names = {e.ns_id: e.namespace for e in on}
        owned = content_directory.owned_keys(on, shard_id)
        for ns_id, doc_key in await store.released(
            c, on[0].org_id, names, erasure_id(erasure), scopes, owned
        ):
            out.setdefault(names[ns_id], set()).add(doc_key)
    return out


def wait_row(
    entry: Entry,
    hold: int,
    erasure: UUID,
    doc_key: bytes,
    user_id: str,
    *,
    done: bool,
    scope_type: str = USER_SCOPE,
    versions: Collection[int] = (),
    decision_keys: Collection[str] = (),
) -> dict[str, Any]:
    """A `hold_waits` row: the erasure `erasure` of scope `scope_type` (of `user_id` for a
    user's, else of `versions`, and for a speaker erasure's with the decisions
    `decision_keys` its release purges) skipped `doc_key` under `hold`, or with `done` ran
    it once no hold named it."""
    return {
        "org_id": entry.org_id,
        "ns_id": entry.ns_id,
        "hold": hold,
        "erasure": erasure,
        "doc_key": doc_key,
        "done": int(done),
        "org": entry.org,
        "namespace": entry.namespace,
        "user_id": user_id,
        "scope_type": scope_type,
        "versions": sorted(versions),
        "decision_keys": sorted(decision_keys),
    }


# -- the release leg ---------------------------------------------------------------------


@dataclass
class Released:
    """What a release pass did: holds whose keys it deleted, erased heads it wrote, erasure
    waits it finished, holds or namespaces it left for unread holds, holds it left
    for a namespace that is not active (`not_active`), and whether it left work a pass could
    do at once (`left`): a full page of holds let go, which more may follow, holds or shards
    past its stop time, namespaces past their shard's share of that time, or a namespace's
    waits past its own share when those read last held one no hold names. A hold on a
    namespace that is not active, waits a hold still names, a failure, and the holds and
    waits a shut cell gate leaves, are left for a later pass and do not set it."""

    holds: int = 0
    erased: int = 0
    waits: int = 0
    unreadable: int = 0
    not_active: int = 0
    left: bool = False
    failed: list[str] = field(default_factory=list)

    def counts(self) -> dict[str, int]:
        return {
            "holds": self.holds,
            "erased": self.erased,
            "waits": self.waits,
            "unreadable": self.unreadable,
            "not_active": self.not_active,
            "failed": len(self.failed),
        }

    def any(self) -> bool:
        return any(self.counts().values())


async def release_holds(result: Released, stop_at: float) -> None:
    """For each hold let go, until `stop_at` (monotonic): the rule on every content
    namespace it covered, then its keys deleted. A hold whose release fails keeps its key,
    so a later pass reads it again; it is noted on the pass, or counted `unreadable` where a
    namespace's holds cannot be read. A hold on a namespace that is not active keeps its key
    too: it is left, counted `not_active`, and not noted as a failure. A pass reads one page
    of the holds let go from a random start, which keeps holds that stay in place from
    filling every page. An org a move between cells fences keeps its holds, with their keys,
    for the cell that serves it after the flip, as its waits are kept
    (`content_erasure.finish_waits`): both cells reach its shards between the fences. While
    the cell gate is shut, when this process's listing may be older than such a fence, the
    walk ends: what it leaves is no work a pass can do at once, and does not set `left`."""
    page = int(settings.content_hold_release_page)
    async with pg.connection() as conn:
        let_go = await hold_keys.let_go(conn, page, secrets.randbits(63))
    for org, owner, hold_no in let_go:
        if time.monotonic() >= stop_at:
            result.left = True
            return
        if org_registry.gate_shut():
            return
        if org_registry.fenced(org):
            continue
        try:
            await _let_go(org, owner, hold_no, result)
        except HoldsUnreadableError:
            result.unreadable += 1
        except Exception as e:  # noqa: BLE001 — one hold's failure leaves the rest to run
            pass_context.note_failure(e, "content hold release")
            named = _named(org, owner, hold_no)
            log.warning(
                "content holds: release of %s left for a later pass: %s", log_value(named), e
            )
            result.failed.append(named)
    result.left |= len(let_go) >= page


def _named(org: str, owner: str, hold_no: int) -> str:
    """The hold by the key of its row, as stored, which names it alone: every owner numbers
    its holds from 1. A log line prints it through `log_value`: an org or a namespace named
    before the name rules keeps its name."""
    return f"{org}/{owner}/H-{hold_no}"


async def _covered(org: str, owner: str) -> list[Entry]:
    """The content namespaces whose documents `owner`'s holds keep: its own, its shadow's
    and its mirrors'."""
    entries = await content_directory.org_entries(org)
    owners = await hold_owners(org, [e.namespace for e in entries])
    return [e for e in entries if owners.get(e.namespace, e.namespace) == owner]


# What this process did for each hold let go whose key it left in place: the namespaces it
# ruled, each as its id, generation and shards, and whether it said that it left the hold. A
# pass that leaves the hold again rules none of them again and says so at debug. A namespace
# is ruled once more when one of the three changes: a namespace erasure gives it a fresh id
# (`content_directory.renumber`) while no target of an active hold applies to it (a mirror
# takes its parent's `source` targets alone), a restore, a move's flip and its org's move
# between cells each serve it at a later generation, and a change of its writer-bucket count
# gives it other shard entries. A flipped one is ruled on both its copies (`apply_rule`); a
# move that is aborted leaves the namespace as recorded, on the copy that took the rule.
#
# An entry is only a reason to skip a rule that ran, so one that is gone costs one more run
# of the rule, which ends no version twice: after a restart, in another process that takes
# the workers lease, an hour after the entry was last written, and when the bound drops it.
_Placed = tuple[int, int, tuple[ShardRange, ...]]
_ruled: TtlCache[tuple[str, str, int], tuple[frozenset[_Placed], bool]] = TtlCache(
    # not a setting: the hour ends an entry that no pass of this process removes (its hold's
    # key deleted by another process, gone with its org, or deleted in a transaction whose
    # answer was lost); a hold that waits longer is only ruled, and said at info, once more
    3600,
    name="knowledge.content_holds_ruled",
    # not a setting: a guard on process memory, the release page at its largest
    # (`content_hold_release_page`), so the holds one pass leaves fit; a hold dropped from
    # it is only ruled once more, and `process_cache_entries` names another bound
    maxsize=10_000,
)


async def _let_go(org: str, owner: str, hold_no: int, result: Released) -> None:
    """Apply the rule on each active content namespace the hold `hold_no` of `owner`
    covered, under its writer leases and once for the hold while its record lives
    (`_ruled`), then delete the hold's key and the source keys under it, and the record once
    that delete committed. A namespace being restored or dropped, or moved and not flipped
    yet, leaves the hold, with its key, for a later pass, counted `not_active`: no pass can
    release it before the namespace is active, so it is not counted in `left`. The first
    pass that leaves it says so at info and the later ones at debug. A flipped move's
    namespace is active: the rule reaches its source copy too (`apply_rule`)."""
    hold, waiting = (org, owner, hold_no), ""
    ruled, said = _ruled.get(hold) or (frozenset[_Placed](), False)
    for entry in await _covered(org, owner):
        placed = (entry.ns_id, entry.generation, entry.shards)
        if entry.state != "active":
            waiting = entry.state
        elif placed not in ruled:
            async with content_writer.operation_leases(
                org, entry.namespace, range(entry.writer_buckets), entry=entry
            ):
                result.erased += await apply_rule(entry, await read(entry))
            ruled |= {placed}
            _ruled.put(hold, (ruled, said))
    if waiting:
        result.not_active += 1
        log.log(
            logging.DEBUG if said else logging.INFO,
            "content holds: release of %s left for a later pass: a namespace it covers is %s",
            log_value(_named(org, owner, hold_no)),
            waiting,
        )
        if not said:
            _ruled.put(hold, (ruled, True))
        return
    async with pg.transaction() as conn:
        await hold_keys.delete_hold(conn, org, owner, hold_no)
    _ruled.pop(hold)
    result.holds += 1


def erasure_id(saga: str) -> UUID:
    """The id a `hold_waits` row records for the erasure `saga`: its ledger id, or a fresh
    one for a step run outside a saga."""
    try:
        return UUID(saga)
    except ValueError:
        return uuid.uuid4()


async def forget_done_waits(c: Any, before: datetime) -> int:
    """Every row of each wait on the shard behind `c` whose done row was written before
    `before`, deleted by key, `content_hold_release_page` keys a read. The waits deleted."""
    return await store.forget_done(c, before, int(settings.content_hold_release_page))


__all__ = [
    "SHARD_SCOPES",
    "USER_SCOPE",
    "Holds",
    "Released",
    "apply_rule",
    "erasure_id",
    "erasures_waiting",
    "forget_done_waits",
    "kept_source_keys",
    "lacking_rows",
    "owner_of",
    "read",
    "read_on",
    "release_holds",
    "rewrap",
    "rule_after_restore",
    "unreadable",
    "wait_row",
    "write_held_keys",
]
