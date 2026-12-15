"""Why the document of a mined decision's lineage edge is gone, as the decision cascade
reads it (docs/architecture/decision-lineage.md, "Causes"). One cause per gone edge,
first match:

1. the edge's own cause, when a privacy cause (an erasure's handoff, a kept edge whose
   record aged out);
2. a privacy removal of the gone head's `doc_id` (any document's with no row): its cause;
3. a restorable removal of that `doc_id`: `source_retired` or `store_retired`;
4. a tombstone whose newest delete or move row is a move: `moved`;
5. a tombstone the sync deleted (`source_sync.retire`): `store_retired`;
6. any other tombstone: `deleted`;
7. no row: `ttl` where documents expire, else `unknown`.

Rules 1 and 2 are the privacy causes that purge; a `deferred` record is never one."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Final

from server.core import pg
from server.identity.app import registration
from server.knowledge.app import document_state
from server.knowledge.app.document_state import HeadFacts, RemovalEvent
from server.knowledge.domain.removals import (
    PRIVACY_CAUSES,
    Removal,
    privacy_removal,
    record_doc_id,
    restorable_removal,
)
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.memory.domain.lineage import LineageEdge
from server.settings import settings

DocRef = tuple[str, str]  # (doc_namespace, source_uri)
CauseKey = tuple[str, str, str]  # (memory_key, doc_namespace, source_uri)
# not a setting: a delete's audit row lands after its tombstone, and a clock skew between
# the writer's hosts moves it either way by less than this
EVENT_SLACK: Final = timedelta(seconds=60)


def utc(at: datetime) -> datetime:
    return at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)


def is_gone(facts: Mapping[DocRef, HeadFacts], ref: DocRef) -> bool:
    """The document has no row, or a deleted head."""
    head = facts.get(ref)
    return head is None or head.deleted


async def causes(
    org: str,
    edges: Sequence[LineageEdge],
    facts: Mapping[DocRef, HeadFacts],
    records: Mapping[DocRef, Sequence[Removal]],
) -> dict[CauseKey, tuple[str, datetime | None]]:
    """(cause, when) for each edge whose document is gone: `when` is the `changed_at` of
    the privacy record that gave the cause (rule 2), else None. `facts` holds the heads
    read where the last write is, `records` the removed or purged records of the gone
    addresses, newest first."""
    gone = [e for e in edges if is_gone(facts, e.address)]
    events = await _events(org, gone, facts)
    no_row_ttl = await _expiring(org, {e.doc_namespace for e in gone if e.address not in facts})
    out: dict[CauseKey, tuple[str, datetime | None]] = {}
    for e in gone:
        head = facts.get(e.address)
        out[(e.key[4], *e.address)] = _cause(
            e, head, records.get(e.address, ()), events.get(e.address), no_row_ttl
        )
    return out


def _cause(
    e: LineageEdge,
    head: HeadFacts | None,
    records: Sequence[Removal],
    event: RemovalEvent | None,
    expiring: Mapping[str, bool],
) -> tuple[str, datetime | None]:
    if e.cause in PRIVACY_CAUSES:
        return e.cause, None
    doc_id = record_doc_id(head.doc_id) if head is not None else None
    private = privacy_removal(records, doc_id)
    if private is not None:
        return private.cause, private.changed_at
    restorable = restorable_removal(records, doc_id)
    if restorable is not None:
        return restorable.cause, None
    if head is None:
        return ("ttl" if expiring.get(e.doc_namespace) else "unknown"), None
    if event is not None and event.event_type == "knowledge.move":
        return "moved", None
    if (
        event is not None
        and event.event_type == "knowledge.delete"
        and (event.actor == SYNC_WORKER_ACTOR)
    ):
        return "store_retired", None
    return "deleted", None


async def _events(
    org: str, gone: Sequence[LineageEdge], facts: Mapping[DocRef, HeadFacts]
) -> dict[DocRef, RemovalEvent]:
    """The newest delete or move row of each tombstoned address, one read per document
    namespace; an older row is of an earlier deletion a restore undid, and does not
    count."""
    deleted_at: dict[DocRef, datetime] = {}
    for e in gone:
        head = facts.get(e.address)
        if head is not None and head.superseded_at is not None:
            deleted_at[e.address] = utc(head.superseded_at)
    by_ns: dict[str, dict[str, datetime]] = defaultdict(dict)
    for (dns, uri), at in deleted_at.items():
        by_ns[dns][uri] = at
    out: dict[DocRef, RemovalEvent] = {}
    for dns, uris in sorted(by_ns.items()):
        since = min(uris.values()) - EVENT_SLACK
        for uri, event in (await document_state.removal_events(org, dns, uris, since)).items():
            if event.ts >= uris[uri] - EVENT_SLACK:
                out[(dns, uri)] = event
    return out


async def _expiring(org: str, namespaces: set[str]) -> dict[str, bool]:
    """namespace → whether its documents expire (a TTL the ClickHouse authority applies;
    the Postgres authority refuses one)."""
    if not namespaces or pg.enabled():
        return {}
    if settings.retention_documents_days > 0:
        return dict.fromkeys(namespaces, True)
    return {
        ns: await registration.namespace_retention_days(org, ns) > 0 for ns in sorted(namespaces)
    }


__all__ = ["CauseKey", "DocRef", "causes", "is_gone", "utc"]
