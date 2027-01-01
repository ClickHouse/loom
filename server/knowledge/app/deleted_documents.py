"""knowledge.list with `deleted_only`: one namespace's deleted documents still inside the
restore window, newest deletion first, with why and by whom each was deleted and the
decisions a restore brings back (docs/features/knowledge.md, "Restoring a deleted
document").

A document removed for privacy is left out: its privacy record of that very `doc_id`, filed
under the name it is stored under (the namespace or its derived shadow), says it is
deleted for good. A page reads on past such documents until it holds `limit` rows
(`filled_pages.filled`), and its cursor stands at the last row it serves. The reason
comes from what the page reads (`deleted_reasons`): the row's own move row, else its
address's newest delete row, and for a page with source copies the active sources, their
exclusion lists as they stand and the source retirement rows."""

from __future__ import annotations

import itertools
import json
import logging
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, NamedTuple

from server.auth.authz import row_in_scope
from server.core import request_work
from server.core.ch import own_write_reads
from server.core.cursors import decode_bound_key, encode_bound_key
from server.core.datetimes import as_aware_utc, to_naive_utc, utc_now
from server.core.error_summary import error_summary
from server.core.errors import CursorOrderChangedError, ValidationError
from server.core.naming import is_shadow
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
from server.knowledge.domain.source_controls import Controls, ControlsUnreadable, decode_controls
from server.knowledge.domain.source_exclusions import ExclusionsUnreadable, of_source
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource, source_tags
from server.knowledge.store import deletions, documents, source_exclusions
from server.knowledge.store import source_controls as controls_store
from server.knowledge.store import sources as source_store
from server.memory.app import decision_lineage
from server.memory.app.decision_lineage import RestorableCounts
from server.memory.app.filled_pages import filled
from server.memory.domain import lineage
from server.memory.domain.provenance import fenced_class
from server.observability import degradations
from server.observability.budget_shape import note_budget_shape
from server.operations.base import Role

log = logging.getLogger(__name__)

# The budget shape of a deleted-documents page (`OP_SHAPE_BUDGETS_P99_MS["knowledge.list"]`).
DELETED_SHAPE = "deleted"
_SOURCE: str = "source:"


class _Why(NamedTuple):
    """What the page read about how its documents left: each row's counting event, by the
    name its document is stored under and its address (`_stored_at`), the active
    sources, the address each active source's exclusion list names, and the retirement
    rows of the page's sources."""

    events: Mapping[tuple[str, str], RemovalEvent]
    active: frozenset[str]
    listed: Mapping[str, str]  # address -> the active source whose list names it
    retirements: Sequence[Retirement]
    sources: Mapping[str, KnowledgeSource]  # the active sources, by name


async def list_deleted(input: KnowledgeListInput) -> KnowledgeListOutput:
    """One page of `input.namespace`'s deleted documents, `limit` a page."""
    note_budget_shape(DELETED_SHAPE)
    org = input.org
    (ns,) = await readable_namespaces(org, input.namespace, [])
    after = _position(input.cursor, org, ns, input.uri_prefix) if input.cursor else None
    withheld = await copy_freshness.withheld(org, [ns])
    window_start = utc_now() - RESTORE_WINDOW
    records: dict[tuple[str, str], list[Removal]] = {}

    async def read(before: Position | None, size: int) -> list[dict[str, Any]]:
        with own_write_reads():  # a document deleted a call ago
            return await documents.list_deleted(
                org,
                ns,
                window_start=window_start,
                before=before,
                uri_prefixes=input.uri_prefix,
                exclude=withheld.sql,
                limit=size,
            )

    async def served(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        records.update(await _records(org, rows))
        # Deleted for good for privacy: that very document's record, never a deferred one.
        return [
            r
            for r in rows
            if privacy_removal(records.get(_stored_at(r), []), record_doc_id(r["doc_id"])) is None
        ]

    # The extra reads grow with the documents removed for privacy: hold the store figures
    # back on every page.
    request_work.withhold_store_parts()
    kept, more = await filled(read, served, _place, after, input.limit, op="knowledge.list")
    for r in kept:
        r["deleted_at"] = as_aware_utc(r["deleted_at"])
    counts = await decision_lineage.restorable_counts(
        org, ns, {r["source_uri"]: r["deleted_at"] for r in kept if not is_shadow(r["namespace"])}
    )
    why = await _why(org, ns, kept)
    past = await _past_retention(org, ns, kept, why.sources)
    writer = await row_in_scope(org, ns, Role.WRITER, hides_answer=False)
    # Where moves took the page's documents, one check a place: a place named only when
    # the caller may read it.
    went = {e.moved_to for e in why.events.values() if e.event_type == "knowledge.move"}
    seen = {p for p in sorted(went - {""}) if await row_in_scope(org, p, hides_answer=False)}
    entries = [
        _entry(
            r,
            counts.get(r["source_uri"], RestorableCounts()),
            records.get(_stored_at(r), []),
            why,
            writer,
            seen,
        )
        for r in kept
    ]
    for r, entry in zip(kept, entries, strict=True):
        if days := past.get(_stored_at(r), 0):
            entry.past_retention, entry.retention_days = True, days
    output = KnowledgeListOutput(
        rows=document_reads.projected(entries, input.fields),
        next_cursor=_cursor(more, org, ns, input.uri_prefix) if more is not None else None,
    )
    output._row_cursor = lambda i: _cursor(_place(kept[i]), org, ns, input.uri_prefix)
    return output


def _stored_at(row: Mapping[str, Any]) -> tuple[str, str]:
    """The row's document as (the name it is stored under, its address)."""
    return str(row["namespace"]), str(row["source_uri"])


async def _records(
    org: str, rows: Sequence[Mapping[str, Any]]
) -> dict[tuple[str, str], list[Removal]]:
    """The `removed` and `purged` records of each of `rows` (`_stored_at`), one page read's
    rows, every row of which the caller's label scope admits, read under the name it is
    stored under, the namespace or its derived shadow, where its removal filed them beside
    its tombstone, its purge and its Postgres head: one read a name the rows hold for each
    `document_removals.MAX_ADDRESSES` of their addresses, the most one read takes, as a
    read past documents removed for privacy can name more."""
    by_name: dict[str, list[str]] = defaultdict(list)
    for r in rows:
        by_name[str(r["namespace"])].append(str(r["source_uri"]))
    out: dict[tuple[str, str], list[Removal]] = {}
    for name, uris in sorted(by_name.items()):
        for part in itertools.batched(uris, document_removals.MAX_ADDRESSES):
            found = await document_removals.removed_records_of(org, name, part)
            out.update(((name, uri), rs) for uri, rs in found.items())
    return out


def _sources(row: Mapping[str, Any]) -> list[str]:
    """The row's source names, sorted, so the first is stable."""
    return sorted(t.removeprefix(_SOURCE) for t in source_tags(list(row["tags"])))


async def _why(org: str, ns: str, rows: Sequence[dict[str, Any]]) -> _Why:
    """The reads behind each row's reason: one events read, keyed by the name each row is
    stored under and its address, each row's from its own deletion time: a delete's row,
    filed under `ns` whichever name the document is stored under, counts for either name,
    and a move's own row only for the row under the name it left; for a page with source
    copies one sources read and one exclusion-lists read, and one retirement read when a
    copy has no event of its own."""
    if not rows:
        return _Why({}, frozenset(), {}, (), {})
    events = await document_state.removal_events(
        org, ns, {_stored_at(r): r["deleted_at"] for r in rows}
    )
    events = _later_events_left_out(rows, events)
    copies = [r for r in rows if _sources(r)]
    if not copies:
        return _Why(events, frozenset(), {}, (), {})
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
    silent = [r for r in copies if _stored_at(r) not in events]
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
            Retirement(
                str(x["source_name"]), str(x["reason"]), str(x["actor"]), as_aware_utc(x["ts"])
            )
            for x in rows_read
        ]
    return _Why(events, frozenset(active), listed, retirements, active)


def _later_events_left_out(
    rows: Sequence[Mapping[str, Any]], events: Mapping[tuple[str, str], RemovalEvent]
) -> dict[tuple[str, str], RemovalEvent]:
    """`events` without the event of the older of two rows at one address on the page, a
    target's and a shadow's, when that event came at or after the newer row's deletion and
    more than `RETIREMENT_MATCH` after the older row's own: a delete's audit row names no
    stored name, so the older row's newest event can be a later removal of the newer row
    (`deletions.removal_events`), and the older row answers no person rather than the
    wrong one. One call that removed both rows stamps its row just after both tombstones,
    so both name its person; two removals within that minute name the newer row's person
    on both. Only the page's rows are compared, both served to the caller, so a row the
    caller is not served changes no answer."""
    by_uri: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for r in rows:
        by_uri[str(r["source_uri"])].append(r)
    out = dict(events)
    for same in by_uri.values():
        ordered = sorted(same, key=lambda r: r["deleted_at"])
        for older, newer in itertools.pairwise(ordered):
            event = out.get(_stored_at(older))
            if (
                event is not None
                and event.ts >= newer["deleted_at"]
                and event.ts > older["deleted_at"] + RETIREMENT_MATCH
            ):
                del out[_stored_at(older)]
    return out


async def _past_retention(
    org: str, ns: str, rows: Sequence[Mapping[str, Any]], active: Mapping[str, KnowledgeSource]
) -> dict[tuple[str, str], int]:
    """(stored name, address) of a row (`_stored_at`) -> the retention in days its
    source's next pass would delete a restored copy under (the test governance applies to
    a head, here on the metadata keys the row selects that date and type it); absent when
    none would. The row's source is its first source name, when active. One controls read
    for the page's sources; an unreadable row or a failed read answers none."""
    first = {_stored_at(r): names[0] for r in rows if (names := _sources(r))}
    names = sorted({n for n in first.values() if n in active})
    if not names:
        return {}
    try:
        stored = await controls_store.read_controls(org, ns, names)
    except Exception as e:  # noqa: BLE001 — Recently deleted answers without the retention warning
        log.warning("knowledge.list deleted: retention unread: %s", e)
        degradations.partial("knowledge.list", "retention_unread", error_summary(e))
        return {}
    controls: dict[str, Controls] = {}
    for name in names:
        src, row = active[name], stored.get(name)
        if row is None:
            continue  # no retention
        try:
            controls[name] = decode_controls(row, kind=src.kind, source_id=src.source_id).controls
        except ControlsUnreadable:
            continue  # governance deletes nothing for it
    now = utc_now()
    out: dict[tuple[str, str], int] = {}
    for r in rows:
        name = first.get(_stored_at(r), "")
        if (c := controls.get(name)) is None or (cutoff := c.cutoff(now)) is None:
            continue
        meta = {
            "source_kind": r.get("source_kind") or None,
            "source_created_at": r.get("source_created_at") or None,
            "source_modified_at": r.get("source_modified_at") or None,
            "source_item_type": r.get("source_item_type") or None,
            "ingested_format": r.get("ingested_format") or None,
        }
        at = lineage.item_time_of(meta)
        if (
            at is not None
            and at < cutoff
            and c.in_scope(active[name].kind, lineage.item_type_of(meta))
        ):
            out[_stored_at(r)] = c.retention_days
    return out


def _entry(
    r: Mapping[str, Any],
    counts: RestorableCounts,
    records: Sequence[Removal],
    why: _Why,
    writer: bool,
    seen: Collection[str],
) -> _KnowledgeListEntry:
    uri = r["source_uri"]
    sources = _sources(r)
    event = why.events.get(_stored_at(r))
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
        record=restorable_removal(records, record_doc_id(r["doc_id"])),
        retirement=retirement,
    )
    actor = event.actor if event is not None else retirement.actor if retirement else ""
    moved_to = ""
    if reason == "moved":
        # Restored where it went, never here: no restore here brings its decisions back.
        counts = RestorableCounts(retired=counts.retired)
        moved_to = event.moved_to if event is not None and event.moved_to in seen else ""
    if is_shadow(r["namespace"]):
        # No decision is mined from a document stored in the derived shadow, so its
        # restore brings none back: the edges at its address are the target's row's.
        counts = RestorableCounts()
    link, date = source_fields.served(r["source_link"], r["source_modified_at"])
    return _KnowledgeListEntry(
        namespace=r["namespace"],
        source_uri=uri,
        title=r["title"] or "",
        source_class=fenced_class(r["source_class"]),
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
        moved_to=moved_to,
        decisions_retired=counts.retired,
        decisions_restorable=counts.restorable,
        decisions_restorable_until=counts.until,
        decisions_restorable_ids=list(counts.ids),
    )


def _scope(org: str, ns: str, prefixes: Sequence[str]) -> list[str]:
    """What a deleted-documents cursor holds for: the namespace and the prefixes."""
    return ["knowledge.list:deleted", org, ns, *sorted(prefixes)]


# A deleted row's place in the page's order, as a cursor bounds it: its deleted_at (naive
# UTC) and its address.
type Position = tuple[datetime, str]


def _place(row: Mapping[str, Any]) -> Position:
    return to_naive_utc(row["deleted_at"]), row["source_uri"]


def _cursor(at: Position, org: str, ns: str, prefixes: Sequence[str]) -> str:
    """The cursor that reads on past `at`, the place of the last row a page serves."""
    deleted_at, uri = at
    bound = [as_aware_utc(deleted_at).isoformat(), uri]
    return encode_bound_key(_scope(org, ns, prefixes), json.dumps(bound, separators=(",", ":")))


def _position(cursor: str, org: str, ns: str, prefixes: Sequence[str]) -> Position:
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
