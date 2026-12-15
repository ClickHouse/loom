"""knowledge.list with `deleted_only`: one namespace's deleted documents still inside the
restore window, newest deletion first, with why and by whom each was deleted and the
decisions a restore brings back (docs/features/knowledge.md, "Restoring a deleted
document").

A document removed for privacy is left out: its privacy record of that very `doc_id` says
it is deleted for good. The reason comes from what the page reads (`deleted_reasons`):
the address's newest delete or move row, and for a page with source copies the active
sources, their exclusion lists as they stand and the source retirement rows."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, NamedTuple

from server.auth.authz import row_in_scope
from server.core.ch import own_write_reads
from server.core.cursors import decode_bound_key, encode_bound_key
from server.core.datetimes import utc_now
from server.core.errors import CursorOrderChangedError, ValidationError
from server.knowledge.api.models_knowledge import (
    KnowledgeListInput,
    KnowledgeListOutput,
    _KnowledgeListEntry,
)
from server.knowledge.app import copy_freshness, document_reads, document_removals, document_state
from server.knowledge.app.document_state import RemovalEvent
from server.knowledge.app.readable import readable_namespaces
from server.knowledge.app.restore import RESTORE_WINDOW
from server.knowledge.domain import source_fields
from server.knowledge.domain.deleted_reasons import (
    RETIREMENT_MATCH,
    Retirement,
    deleted_reason,
    matched_retirement,
)
from server.knowledge.domain.removals import (
    Removal,
    privacy_removal,
    record_doc_id,
    restorable_removal,
)
from server.knowledge.domain.source_exclusions import ExclusionsUnreadable, of_source
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, source_tags
from server.knowledge.store import deletions, documents, source_exclusions
from server.knowledge.store import sources as source_store
from server.memory.app import decision_lineage
from server.memory.app.decision_lineage import RestorableCounts
from server.observability.budget_shape import note_budget_shape
from server.operations.base import Role

# The budget shape of a deleted-documents page (`OP_SHAPE_BUDGETS_P99_MS["knowledge.list"]`).
DELETED_SHAPE = "deleted"
_SOURCE: str = "source:"


class _Why(NamedTuple):
    """What the page read about how its documents left: each address's counting event,
    the active sources, the address each active source's exclusion list names, and the
    retirement rows of the page's sources."""

    events: Mapping[str, RemovalEvent]
    active: frozenset[str]
    listed: Mapping[str, str]  # address -> the active source whose list names it
    retirements: Sequence[Retirement]


async def list_deleted(input: KnowledgeListInput) -> KnowledgeListOutput:
    """One page of `input.namespace`'s deleted documents, `limit` a page."""
    note_budget_shape(DELETED_SHAPE)
    org = input.org
    (ns,) = await readable_namespaces(org, input.namespace, [])
    after = _position(input.cursor, org, ns, input.uri_prefix) if input.cursor else None
    withheld = await copy_freshness.withheld(org, [ns])
    with own_write_reads():  # a document deleted a call ago
        rows = await documents.list_deleted(
            org,
            ns,
            window_start=utc_now() - RESTORE_WINDOW,
            before=after,
            uri_prefixes=input.uri_prefix,
            exclude=withheld.sql,
            limit=input.limit + 1,
        )
    page = rows[: input.limit]
    for r in page:
        r["deleted_at"] = _utc(r["deleted_at"])
    records = await document_removals.removed_records_of(org, ns, [r["source_uri"] for r in page])
    # Deleted for good for privacy: that very document's record, never a deferred one.
    kept = [
        r
        for r in page
        if privacy_removal(records.get(r["source_uri"], []), record_doc_id(r["doc_id"])) is None
    ]
    counts = await decision_lineage.restorable_counts(
        org, ns, {r["source_uri"]: r["deleted_at"] for r in kept}
    )
    why = await _why(org, ns, kept)
    writer = await row_in_scope(org, ns, Role.WRITER, hides_answer=False)
    entries = [
        _entry(r, counts.get(r["source_uri"], RestorableCounts()), records, why, writer)
        for r in kept
    ]
    return KnowledgeListOutput(
        rows=document_reads.projected(entries, input.fields),
        next_cursor=(
            _cursor(page[-1], org, ns, input.uri_prefix) if len(rows) > input.limit else None
        ),
    )


def _utc(at: datetime) -> datetime:
    return at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)


def _sources(row: Mapping[str, Any]) -> list[str]:
    """The row's source names, sorted, so the first is stable."""
    return sorted(t.removeprefix(_SOURCE) for t in source_tags(list(row["tags"])))


async def _why(org: str, ns: str, rows: Sequence[dict[str, Any]]) -> _Why:
    """The reads behind each row's reason: one events read; for a page with source copies
    one sources read and one exclusion-lists read, and one retirement read when a copy
    has no event of its own."""
    if not rows:
        return _Why({}, frozenset(), {}, ())
    first = min(r["deleted_at"] for r in rows)
    got = await document_state.removal_events(
        org, ns, [r["source_uri"] for r in rows], first - RETIREMENT_MATCH
    )
    # An event older than the tombstone is of an earlier deletion a restore undid.
    events = {
        r["source_uri"]: got[r["source_uri"]]
        for r in rows
        if r["source_uri"] in got and got[r["source_uri"]].ts >= r["deleted_at"] - RETIREMENT_MATCH
    }
    copies = [r for r in rows if _sources(r)]
    if not copies:
        return _Why(events, frozenset(), {}, ())
    active = {s.name: s for s in await source_store.list_sources(org, ns)}
    names = sorted({n for r in copies for n in _sources(r) if n in active})
    stored = await source_exclusions.read(org, ns, names)
    listed: dict[str, str] = {}
    for name in names:
        held = stored.get(name)
        if held is None:
            continue
        try:
            entries = of_source(active[name].source_id, held.source_id, held.detail)
        except ExclusionsUnreadable:
            continue  # an unreadable list names no address
        for entry in entries:
            listed.setdefault(entry.source_uri, name)
    silent = [r for r in copies if r["source_uri"] not in events]
    retirements: list[Retirement] = []
    if silent:
        rows_read = await deletions.retirements(
            org,
            ns,
            sorted({n for r in silent for n in _sources(r)}),
            since=min(r["deleted_at"] for r in silent),
            until=max(r["deleted_at"] for r in silent) + RETIREMENT_MATCH,
        )
        retirements = [
            Retirement(str(x["source_name"]), str(x["reason"]), str(x["actor"]), _utc(x["ts"]))
            for x in rows_read
        ]
    return _Why(events, frozenset(active), listed, retirements)


def _entry(
    r: Mapping[str, Any],
    counts: RestorableCounts,
    records: Mapping[str, Sequence[Removal]],
    why: _Why,
    writer: bool,
) -> _KnowledgeListEntry:
    uri = r["source_uri"]
    sources = _sources(r)
    event = why.events.get(uri)
    retirement = (
        matched_retirement(why.retirements, sources, r["deleted_at"]) if event is None else None
    )
    reason, source = deleted_reason(
        sources=sources,
        active=why.active,
        listed_by=why.listed.get(uri, ""),
        event_type=event.event_type if event is not None else "",
        event_actor=event.actor if event is not None else "",
        sync_actor=SYNC_WORKER_ACTOR,
        record=restorable_removal(records.get(uri, []), record_doc_id(r["doc_id"])),
        retirement=retirement,
    )
    actor = event.actor if event is not None else retirement.actor if retirement else ""
    link, date = source_fields.served(r["source_link"], r["source_modified_at"])
    return _KnowledgeListEntry(
        namespace=r["namespace"],
        source_uri=uri,
        title=r["title"] or "",
        description=r["description"] or "",
        tags=list(r["tags"]),
        ingested_at=r["ingested_at"],
        chunk_count=0,
        superseded=True,
        has_blob=bool(r["has_blob"]),
        blob_size=int(r["blob_size"] or 0),
        blob_content_type=r["blob_content_type"] or "",
        original_filename=r["original_filename"] or "",
        source_link=link,
        source_modified_at=date,
        deleted_at=r["deleted_at"],
        deleted_reason=reason,
        deleted_source=source,
        deleted_by=actor if writer and actor != SYNC_WORKER_ACTOR else "",
        decisions_retired=counts.retired,
        decisions_restorable=counts.restorable,
        decisions_restorable_until=counts.until,
        decisions_restorable_ids=list(counts.ids),
    )


def _scope(org: str, ns: str, prefixes: Sequence[str]) -> list[str]:
    """What a deleted-documents cursor holds for: the namespace and the prefixes."""
    return ["knowledge.list:deleted", org, ns, *sorted(prefixes)]


def _cursor(last: Mapping[str, Any], org: str, ns: str, prefixes: Sequence[str]) -> str:
    bound = [last["deleted_at"].isoformat(), last["source_uri"]]
    return encode_bound_key(_scope(org, ns, prefixes), json.dumps(bound, separators=(",", ":")))


def _position(cursor: str, org: str, ns: str, prefixes: Sequence[str]) -> tuple[datetime, str]:
    """The (deleted_at, source_uri) a deleted-documents cursor carries. An ordinary list's
    cursor of this namespace answers CURSOR_ORDER_CHANGED; any other one, 422."""
    try:
        key = decode_bound_key(cursor, _scope(org, ns, prefixes))
    except ValidationError:
        if document_reads.list_cursor_reads(cursor, org, [ns]):
            raise CursorOrderChangedError(
                "Start again without a cursor to list deleted documents."
            ) from None
        raise
    at, uri = json.loads(key)
    return datetime.fromisoformat(at).astimezone(UTC).replace(tzinfo=None), uri
