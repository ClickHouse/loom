"""Writes of entity records: a catalogue's or an identity stream's records of one kind
(docs/architecture/entity-identity.md#entity-kinds-and-records).

One origin owns each key while its record is live. A write stores the records that are
new or whose identity content changed, each with the aliases it owns (its declared
aliases and the lookup alias of each non-contact match value). The aliases are written
before the records: the record row is the commit marker, so a write cut between the two
leaves aliases the next write asserts again identically. The writes of one kind in one
namespace hold one cluster lease from the owners read to the last insert, so of two
origins writing the same new key, the second reads the first's row and is refused;
neither interleaves its aliases with the other's.

A catalogue's write names the partitions its snapshot holds back: it writes the rows of
the others, then retires each live record of the origin stored outside the held partitions
whose key the whole snapshot no longer holds, reading the origin's live records a page at a
time. A retired record keeps resolving for the history window
(`knowledge_entity_catalog_history_days`); `remove_expired` then tombstones its aliases and
deletes every version of it, under the same lease, so no write interleaves.
"""

from __future__ import annotations

import json
import logging
import time
from collections import Counter
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from itertools import batched
from typing import Final

from server.auth import machines
from server.core import governance_journal, instances, leases
from server.core.ch import sequential_reads
from server.core.datetimes import naive_utc_now_ms
from server.core.errors import OverloadedError, ValidationError
from server.core.listed_names import quoted_name
from server.core.naming import is_reserved_name
from server.identity.app.namespace_ontology import entity_kind
from server.knowledge.app import item_links_write, suppression
from server.knowledge.domain.item_links import AliasAssertion, AliasReason, Writer, passing
from server.memory.app import entity_key
from server.memory.domain.entity_kinds import (
    ENTITY_PERSON_MIGRATION,
    ENTITY_RECORDS_MIGRATION,
    ORIGIN_RE,
    PUT_ROWS_MAX,
    RecordInput,
    address_of,
    digest,
    fits_spec,
)
from server.memory.domain.provenance import is_pipeline_actor
from server.memory.store import entity_records as store

log = logging.getLogger(__name__)

# not a setting: the records whose aliases and rows one statement pair writes
CHUNK_RECORDS: Final = 5_000
FOREIGN_NAMED_MAX: Final = 100  # not a setting: the keys of other origins a result names
# not a setting: a held lease is renewed, so its TTL is the takeover wait once a writer died
_LEASE_TTL_S: Final = 60
LEASE_WAIT_S: Final = 30  # not a setting: a second write of the kind waits, then answers a retry
_RECORD_REASONS: Final = frozenset({AliasReason.EXTERNAL_KEY, AliasReason.LOOKUP_FORM})
# not a setting: the expired records one removal deletes; a larger backlog drains over later runs
REMOVE_BATCH: Final = 2_000


@dataclass(frozen=True)
class PutResult:
    written: int
    unchanged: int
    # keys another live origin owns, not written (at most FOREIGN_NAMED_MAX named)
    refused_foreign_origin: tuple[str, ...]
    # records refused, by reason: `spec_mismatch` for one the kind's spec does not take or
    # that is not in the form `record_input` builds, a contact in clear included
    # (`fits_spec`), `person_excluded` for one holding a contact of a person an erasure
    # keeps out of the namespace, `duplicate_key` for a key given again in one write,
    # `foreign_origin` for every key another live origin owns
    refused: Mapping[str, int]
    # values `record_input` left out of the records, by reason (`contact`, `address_invalid`)
    dropped: Mapping[str, int]
    # the positions in the write's rows of the records refused, whatever the reason
    refused_rows: tuple[int, ...] = ()
    # live records of the origin retired: stored in a partition the write did not hold,
    # their key in none of its rows
    retired: int = 0


async def put_records(
    org: str,
    namespace: str,
    kind: str,
    origin: str,
    rows: Sequence[RecordInput],
    *,
    held: Collection[str] | None = None,
    actor: str,
    source_class: str,
) -> PutResult:
    """Store `origin`'s records of `kind` in `namespace` that are new or changed. With
    `held`, `rows` is the origin's whole snapshot: the rows of a held partition are not
    written and its records are left as they are, and each live record of the origin
    stored in any other partition whose key no row holds, or only a refused one, is
    retired (`PutResult.retired`), a partition no row names included. Without, nothing is
    retired. A record
    the kind's stored spec does not take is refused, whatever spec built it, and so is one
    holding a contact in clear or a match or person key that is no keyed hash, and one
    holding a contact of a person an erasure keeps out of the namespace; a key another
    origin owns live is refused and named; a retired one is taken over and keeps its first
    sighting. Raises OverloadedError (`rollout_incomplete`) until every live replica
    stores entity records and links, and for a person kind until every one erases them,
    while another write of the kind in the namespace keeps its lease, and while the
    namespace's keep-out entries cannot be read or when they change during the write;
    ValidationError for a mirror's or a code store's namespace, a kind with no spec, an
    origin of another form, an actor that is no pipeline's own
    (`provenance.is_pipeline_actor`: an erasure finds a record by its person keys, never by
    its actor, so a principal stored on one would outlive its person's erasure) or more
    than PUT_ROWS_MAX rows; and EntityKeyUnavailable while the entity hash key cannot
    load."""
    if not (
        await instances.fleet_at_cached(ENTITY_RECORDS_MIGRATION)
        and await item_links_write.links_open()
    ):
        raise OverloadedError(
            machines.ROLLOUT_INCOMPLETE, retry_after_s=30, reason="rollout_incomplete"
        )
    await entity_key.ensure()
    if is_reserved_name(namespace):
        raise ValidationError(
            "entity records live in an ordinary namespace, never a mirror or a code store",
            reason="namespace_kind",
        )
    spec = await entity_kind(org, namespace, kind)
    if spec is None:
        raise ValidationError(
            f"{quoted_name(kind)} is no entity kind of {quoted_name(namespace)}",
            reason="kind_unknown",
            field="kind",
        )
    if spec.person and not await instances.fleet_at_cached(ENTITY_PERSON_MIGRATION):
        # A replica without the person erasure's entity step would leave such a record.
        raise OverloadedError(
            machines.ROLLOUT_INCOMPLETE, retry_after_s=30, reason="rollout_incomplete"
        )
    if not ORIGIN_RE.fullmatch(origin):
        raise ValidationError(
            "origin is catalog:<source>/<operation> or stream:<source>", reason="origin_invalid"
        )
    if not is_pipeline_actor(actor):
        raise ValidationError(
            "entity records are written as a pipeline's own actor, never a principal",
            reason="actor_invalid",
            field="actor",
        )
    if len(rows) > PUT_ROWS_MAX:
        raise ValidationError(
            f"a write takes at most {PUT_ROWS_MAX} records", reason="limit", limit=PUT_ROWS_MAX
        )
    kept = await _kept_out(org, namespace) if any(r.keep_out_hashes for r in rows) else None
    kept_out = {h for e in kept.entries for h in e.person.emails} if kept else set()
    refused: Counter[str] = Counter()
    dropped: Counter[str] = Counter()
    distinct: dict[str, RecordInput] = {}
    position: dict[str, int] = {}
    refused_rows: list[int] = []
    holding = None if held is None else frozenset(held)
    for at, r in enumerate(rows):
        if holding is not None and r.partition in holding:
            continue  # a partition this write leaves as it is
        dropped.update(r.dropped)
        if not fits_spec(kind, spec, r):
            refused["spec_mismatch"] += 1
        elif kept_out.intersection(r.keep_out_hashes):
            refused["person_excluded"] += 1
        elif r.key in distinct:
            refused["duplicate_key"] += 1
        else:
            distinct[r.key], position[r.key] = r, at
            continue
        refused_rows.append(at)
    try:
        async with leases.cluster_lease(
            lease_name(org, namespace, kind), ttl_s=_LEASE_TTL_S, wait_s=LEASE_WAIT_S
        ):
            written, unchanged, foreign = await _write(
                org,
                namespace,
                kind,
                origin,
                distinct,
                Writer(actor=actor, source_class=source_class),
                applied=None if kept is None else suppression.applied_ids(kept),
            )
            retired = (
                0
                if holding is None
                else await _retire_gone(org, namespace, kind, origin, rows, set(distinct), holding)
            )
    except leases.LeaseBusy:
        raise OverloadedError(
            "another write of these entity records is under way; retry", retry_after_s=30
        ) from None
    if foreign:
        refused["foreign_origin"] = len(foreign)
        refused_rows += (position[key] for key in foreign)
    result = PutResult(
        written=written,
        unchanged=unchanged,
        refused_foreign_origin=tuple(foreign[:FOREIGN_NAMED_MAX]),
        refused=dict(refused),
        dropped=dict(dropped),
        refused_rows=tuple(sorted(refused_rows)),
        retired=retired,
    )
    log.info(
        "entity records of %s/%s kind %s from %s: %d written, %d unchanged, %d retired, "
        "refused %s, dropped %s",
        org,
        namespace,
        kind,
        origin,
        result.written,
        result.unchanged,
        result.retired,
        result.refused,
        result.dropped,
    )
    return result


async def _retire_gone(
    org: str,
    namespace: str,
    kind: str,
    origin: str,
    rows: Sequence[RecordInput],
    taken: Collection[str],
    held: frozenset[str],
) -> int:
    """Retire the origin's live records stored outside the `held` partitions, a partition
    no row names included, that the snapshot `rows` no longer holds: in no row of a held
    partition, and in none the write `taken` (a refused row counts as absent), so a record
    that moved to another partition stays. Every live record of the origin is read, a page
    at a time: a held partition keeps its records live however many another one gains, so
    they may pass PUT_ROWS_MAX. Answers the records retired."""
    holds = {r.key for r in rows if r.partition in held}.union(taken)
    at, retired = naive_utc_now_ms(), 0
    async for page in _live_pages(org, namespace, kind, origin):
        gone = [row.key for row in page if row.partition not in held and row.key not in holds]
        retired += await store.retire(org, namespace, kind, origin, gone, at)
    return retired


async def _live_pages(
    org: str, namespace: str, kind: str, origin: str
) -> AsyncIterator[list[store.LiveRow]]:
    """`origin`'s live records of `kind` in key order, PUT_ROWS_MAX at a time, each page
    read on every replica's writes once the caller is done with the one before."""
    after = ""
    while True:
        with sequential_reads():
            page = await store.live_of_origin(
                org, namespace, kind, origin, after=after, limit=PUT_ROWS_MAX
            )
        if page:
            yield page
        if len(page) < PUT_ROWS_MAX:
            return
        after = page[-1].key


async def retire_origin(org: str, namespace: str, kind: str, origin: str, at: datetime) -> int:
    """Retire every live record of `origin`'s of `kind` with `at` as its retirement time,
    under the kind's lease: a catalogue no approved spec declares any more, which passes
    its removal time, so the records' history window ends with the catalogue's. The records
    keep resolving for that window. Answers the records retired; OverloadedError while
    another write of the kind keeps the lease."""
    retired = 0
    try:
        async with leases.cluster_lease(
            lease_name(org, namespace, kind), ttl_s=_LEASE_TTL_S, wait_s=LEASE_WAIT_S
        ):
            async for page in _live_pages(org, namespace, kind, origin):
                keys = [row.key for row in page]
                retired += await store.retire(org, namespace, kind, origin, keys, at)
    except leases.LeaseBusy:
        raise OverloadedError(
            "another write of these entity records is under way; retry", retry_after_s=30
        ) from None
    return retired


async def retired_left(org: str, namespace: str, kind: str, origin: str) -> bool:
    """Whether `origin` still holds a retired record of `kind`, inside the history window
    or past it, read on every replica's writes."""
    with sequential_reads():
        return await store.retired_left(org, namespace, kind, origin)


async def remove_expired(
    org: str,
    namespace: str,
    kind: str,
    origin: str,
    history_days: int,
    *,
    actor: str,
    limit: int = REMOVE_BATCH,
) -> int:
    """Remove `origin`'s records of `kind` retired before the history window, at most
    `limit` by key, under the kind's lease: the aliases each asserted up to its retired
    version are tombstoned first, so no alias outlives its record, then every version of
    each key up to that version is deleted. A key written again since keeps its new row and
    its aliases. `actor` is the remover. Answers the records removed; OverloadedError while
    another write of the kind keeps the lease."""
    try:
        async with leases.cluster_lease(
            lease_name(org, namespace, kind), ttl_s=_LEASE_TTL_S, wait_s=LEASE_WAIT_S
        ):
            cuts = await store.expired(
                org, namespace, kind, origin, history_days=history_days, limit=limit
            )
            if not cuts:
                return 0
            owners = {address_of(kind, key): version for key, version in cuts.items()}
            await item_links_write.retract_aliases(org, namespace, owners, actor=actor)
            with governance_journal.not_journalled("entity.record_expiry"):
                await store.delete_up_to(org, namespace, kind, cuts)
    except leases.LeaseBusy:
        raise OverloadedError(
            "another write of these entity records is under way; retry", retry_after_s=30
        ) from None
    log.info(
        "entity records of %s/%s kind %s from %s: %d past the history window removed",
        org,
        namespace,
        kind,
        origin,
        len(cuts),
    )
    return len(cuts)


_KEEP_OUT_UNREAD: Final = "the namespace's erasure keep-out list could not be read"


async def _kept_out(org: str, namespace: str) -> suppression.Suppressor:
    """The namespace's active keep-out entries, each naming the email hashes
    (`person_hash`) of a person an erasure keeps out of its later writes. OverloadedError
    when they cannot be read, so nothing is written past an entry."""
    try:
        return await suppression.suppressor(org, namespace)
    except suppression.SuppressionUnreadable:
        raise OverloadedError(
            f"{_KEEP_OUT_UNREAD}; nothing was written, retry", retry_after_s=60
        ) from None


async def _keep_out_unchanged(org: str, namespace: str, applied: frozenset[str]) -> None:
    """Under the lease, before a chunk is stored: OverloadedError when the namespace's
    keep-out entries are no longer the `applied` ones the records were refused by, or
    cannot be read. An erasure that wrote an entry since may have erased the person's
    records already, and a chunk stored after it would bring one back."""
    try:
        now = await suppression.entry_ids(org, namespace)
    except suppression.SuppressionUnreadable:
        raise OverloadedError(
            f"{_KEEP_OUT_UNREAD}; nothing more was written, retry", retry_after_s=60
        ) from None
    if now != applied:
        raise OverloadedError(
            "a person erasure started in this namespace while these records were written; "
            "nothing more was written, retry",
            retry_after_s=30,
        )


def lease_name(org: str, namespace: str, kind: str) -> str:
    """The lease every write of `kind`'s records in `namespace` holds."""
    return "entity-records:" + json.dumps([org, namespace, kind])


async def _write(
    org: str,
    namespace: str,
    kind: str,
    origin: str,
    records: Mapping[str, RecordInput],
    writer: Writer,
    *,
    applied: frozenset[str] | None,
) -> tuple[int, int, list[str]]:
    """Store the new and changed ones of `records` (by key), each chunk's aliases before
    its rows: (written, unchanged, the keys another live origin owns). The caller holds
    the kind's lease. With `applied`, the ids of the keep-out entries the records were
    refused by, each chunk is stored only while they are still the namespace's."""
    held = await store.owners(org, namespace, kind, list(records))
    foreign: list[str] = []
    unchanged = 0
    changed: list[tuple[RecordInput, str]] = []
    for key, r in records.items():
        owner, d = held.get(key), digest(r)
        if owner is not None and owner.state == "live" and owner.origin != origin:
            foreign.append(key)
        elif owner is not None and owner.state == "live" and owner.digest == d:
            unchanged += 1
        else:
            changed.append((r, d))
    for part in batched(changed, CHUNK_RECORDS):
        if applied is not None:
            await _keep_out_unchanged(org, namespace, applied)
        owned = {address_of(kind, r.key): _aliases(kind, r) for r, _ in part}
        await item_links_write.assert_aliases(
            org, namespace, owned, writer=writer, reasons=_RECORD_REASONS, source_name=origin
        )
        now, now_ns = naive_utc_now_ms(), time.time_ns()
        rows_out = []
        for r, d in part:
            owner = held.get(r.key)
            rows_out.append(
                store.record_row(
                    org,
                    namespace,
                    kind,
                    origin,
                    r,
                    actor=writer.actor,
                    source_class=writer.source_class,
                    first_seen=owner.first_seen if owner else now,
                    now=now,
                    version=passing(now_ns, owner.version) if owner else now_ns,
                    digest=d,
                )
            )
        await store.insert(rows_out)
    return len(changed), unchanged, foreign


def _aliases(kind: str, r: RecordInput) -> list[AliasAssertion]:
    """The aliases a record owns: each declared alias as an external key, and each
    non-contact match value's address as a lookup form."""
    canonical = address_of(kind, r.key)
    return [
        *(AliasAssertion(a, canonical, AliasReason.EXTERNAL_KEY) for a in r.aliases),
        *(AliasAssertion(a, canonical, AliasReason.LOOKUP_FORM) for a in r.lookup_aliases),
    ]
