"""Writes of entity records: a catalogue's or an identity stream's records of one kind
(docs/architecture/entity-identity.md#entity-kinds-and-records).

One origin owns each key while its record is live. A write stores the records that are
new or whose identity content changed, each with the aliases it owns (its declared
aliases and the lookup alias of each non-contact match value), and never retires one.
The aliases are written before the records: the record row is the commit marker, so a
write cut between the two leaves aliases the next write asserts again identically. The
writes of one kind in one namespace hold one cluster lease from the owners read to the
last insert, so of two origins writing the same new key, the second reads the first's
row and is refused; neither interleaves its aliases with the other's.
"""

from __future__ import annotations

import json
import logging
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import batched
from typing import Final

from server.auth import machines
from server.core import leases
from server.core.datetimes import naive_utc_now_ms
from server.core.errors import OverloadedError, ValidationError
from server.core.listed_names import quoted_name
from server.core.naming import is_reserved_name
from server.identity.app.namespace_ontology import entity_kind
from server.knowledge.app import item_links_write
from server.knowledge.domain.item_links import AliasAssertion, AliasReason, Writer, passing
from server.memory.app import entity_key
from server.memory.domain.entity_kinds import (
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
_LEASE_WAIT_S: Final = 30  # not a setting: a second write of the kind waits, then answers a retry
_RECORD_REASONS: Final = frozenset({AliasReason.EXTERNAL_KEY, AliasReason.LOOKUP_FORM})


@dataclass(frozen=True)
class PutResult:
    written: int
    unchanged: int
    # keys another live origin owns, not written (at most FOREIGN_NAMED_MAX named)
    refused_foreign_origin: tuple[str, ...]
    # records refused, by reason: `spec_mismatch` for one the kind's spec does not take or
    # that is not in the form `record_input` builds, a contact in clear included
    # (`fits_spec`), `duplicate_key` for a key given again in one write, `foreign_origin`
    # for every key another live origin owns
    refused: Mapping[str, int]
    # values `record_input` left out of the records, by reason (`contact`, `address_invalid`)
    dropped: Mapping[str, int]


async def put_records(
    org: str,
    namespace: str,
    kind: str,
    origin: str,
    rows: Sequence[RecordInput],
    *,
    actor: str,
    source_class: str,
) -> PutResult:
    """Store `origin`'s records of `kind` in `namespace` that are new or changed. A record
    the kind's stored spec does not take is refused, whatever spec built it, and so is one
    holding a contact in clear or a match or person key that is no keyed hash; a key another
    origin owns live is refused and named; a retired one is taken over and keeps its first
    sighting. Raises OverloadedError (`rollout_incomplete`) until every live replica
    stores entity records and links, and while another write of the kind in the namespace
    keeps its lease; ValidationError for a mirror's or a code store's namespace, a kind
    with no spec, a person kind, an origin of another form, an actor that is no pipeline's
    own (`provenance.is_pipeline_actor`: no user axis covers a record, so a principal
    stored on one would outlive its person's erasure) or more than PUT_ROWS_MAX rows; and
    EntityKeyUnavailable while the entity hash key cannot load."""
    if not (
        await machines.fleet_at_cached(ENTITY_RECORDS_MIGRATION)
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
    if spec.person:
        raise ValidationError(
            "person kinds are written once person erasure covers them",
            reason="kind_needs_person_erasure",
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
    refused: Counter[str] = Counter()
    dropped: Counter[str] = Counter()
    distinct: dict[str, RecordInput] = {}
    for r in rows:
        dropped.update(r.dropped)
        if not fits_spec(kind, spec, r):
            refused["spec_mismatch"] += 1
        elif r.key in distinct:
            refused["duplicate_key"] += 1
        else:
            distinct[r.key] = r
    try:
        async with leases.cluster_lease(
            lease_name(org, namespace, kind), ttl_s=_LEASE_TTL_S, wait_s=_LEASE_WAIT_S
        ):
            written, unchanged, foreign = await _write(
                org,
                namespace,
                kind,
                origin,
                distinct,
                Writer(actor=actor, source_class=source_class),
            )
    except leases.LeaseBusy:
        raise OverloadedError(
            "another write of these entity records is under way; retry", retry_after_s=30
        ) from None
    if foreign:
        refused["foreign_origin"] = len(foreign)
    result = PutResult(
        written=written,
        unchanged=unchanged,
        refused_foreign_origin=tuple(foreign[:FOREIGN_NAMED_MAX]),
        refused=dict(refused),
        dropped=dict(dropped),
    )
    log.info(
        "entity records of %s/%s kind %s from %s: %d written, %d unchanged, refused %s, dropped %s",
        org,
        namespace,
        kind,
        origin,
        result.written,
        result.unchanged,
        result.refused,
        result.dropped,
    )
    return result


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
) -> tuple[int, int, list[str]]:
    """Store the new and changed ones of `records` (by key), each chunk's aliases before
    its rows: (written, unchanged, the keys another live origin owns). The caller holds
    the kind's lease."""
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
