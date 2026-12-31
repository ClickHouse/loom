"""The current version of a mined decision (docs/architecture/decision-lineage.md, Versions
and scopes): the version said latest among those still held is the key's active record,
its memory row states it, and the held versions' intervals tile by said time.

The caller holds the decision's review lease (`decision_review.review_lease`), as the
placement of a mined candidate, the per-edge retire and a privacy purge do: the lease is
not re-entrant, so these functions never take it. Every read a write is built from runs
with the write's own consistency (`ch.own_write_reads`), and a read that decides what is
retired or which source a decision keeps runs as a decision statement
(`ch.decision_reads`)."""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from typing import Any, Final

from fastapi import HTTPException

from server.core import audit_label
from server.core.ch import decision_reads, own_write_reads
from server.core.datetimes import as_aware_utc, to_naive_utc
from server.core.errors import LoomServerError, PreconditionFailedError
from server.core.hashing import sha256_value
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import decisions as svc
from server.memory.app.records import UNSET, RecordChange, restamp_records
from server.memory.domain import decision_versions
from server.memory.domain.decision_people import people_tags, read_people
from server.memory.domain.decision_rederive import states_nothing
from server.memory.domain.decision_schema import PEOPLE_FAMILY, PROPOSED_TAG, SCHEMA_NAME
from server.memory.domain.decision_statement import memory_value
from server.memory.domain.decision_versions import stamp_of
from server.memory.domain.labels import LabelSet
from server.memory.domain.lineage import (
    AUTHOR_STANCES,
    EXTRACTOR_AGENT,
    EXTRACTOR_WRITER,
    SUPPORTING_STATES,
    LineageEdge,
    MemoryKey,
    citation_prefix,
    own_edges,
)
from server.memory.store import (
    Identity,
    KindRecord,
    MemoryRow,
    build_revision_row,
    decision_sources,
    get_by_key,
    identity_key,
    insert_versions_over_heads,
    next_version,
    records,
    retire_vectors_for_keys,
    serialize_value,
    version_over,
    written_now,
)

log = logging.getLogger(__name__)

# The audit row of each write that changes a decision's versions.
VERSION_AUDIT: Final = "decision.version"
# The refusals of the memory row's move that every later write meets again: the blacklist
# refuses the text, or a lock refuses the change of value.
ROW_REFUSALS: Final = frozenset({"BLACKLISTED", "LOCKED"})


def row_refusal(e: BaseException) -> str | None:
    """The code of `e`, a LoomServerError or an HTTPException with a coded detail, when it
    is one of ROW_REFUSALS; None otherwise."""
    if isinstance(e, LoomServerError):
        code: object = e.code
    elif isinstance(e, HTTPException) and isinstance(e.detail, dict):
        code = e.detail.get("code")
    else:
        return None
    return code if isinstance(code, str) and code in ROW_REFUSALS else None


def extractor_identity(org: str, namespace: str) -> Identity:
    """The extractor's identity in `namespace`: the writer of the decision rows read here."""
    agent, user_id, session_id = EXTRACTOR_WRITER
    return Identity(
        org=org, namespace=namespace, agent=agent, user_id=user_id, session_id=session_id
    )


def _same_time(a: datetime | None, b: datetime | None) -> bool:
    if a is None or b is None:
        return a is b
    return as_aware_utc(a) == as_aware_utc(b)


def settled_changes(
    held: Sequence[KindRecord],
    retire: Collection[str],
    *,
    ordinal: int,
    purging: Collection[str] = (),
) -> tuple[str | None, dict[str, RecordChange]]:
    """The current record id and the changes that settle a key's `held` versions (active
    and superseded) once `retire` is tombstoned and `purging` (the versions its caller
    purges next) is left out: the version said latest (ingest time breaking ties) becomes
    active and takes the revision `ordinal` + 1 when it was not active, an active one it
    replaces is superseded, and each remaining version's `valid_to` becomes the next
    one's start, None for the latest. A version of `purging` is held until its purge with
    an empty interval (`valid_to` at its own start), superseded when it was active, so a
    read about any time answers the version left in its place while the version reader
    still lists it for the purge. A change is made only where a value moves. None and no
    change when no version would remain."""
    left = [r for r in held if r.record_id not in retire and r.record_id not in purging]
    if not left:
        return None, {}
    ordered = decision_versions.oldest_first([stamp_of(r) for r in left])
    by_id = {r.record_id: r for r in held}
    chosen = ordered[-1].record_id
    changes: dict[str, RecordChange] = {}
    for rid in sorted(set(retire) & by_id.keys()):
        r = by_id[rid]
        changes[rid] = RecordChange(
            svc.parse_record_json(r.record_json), read_version=r.version, status="tombstoned"
        )
    for rid in sorted((set(purging) - set(retire)) & by_id.keys()):
        gone = by_id[rid]
        empty = to_naive_utc(decision_versions.start(stamp_of(gone)))
        active = gone.status == "active"
        if not active and _same_time(gone.valid_to, empty):
            continue
        changes[rid] = RecordChange(
            svc.parse_record_json(gone.record_json),
            read_version=gone.version,
            valid_to=empty,
            status="superseded" if active else UNSET,
        )
    for n, stamp in enumerate(ordered):
        r = by_id[stamp.record_id]
        after = ordered[n + 1] if n + 1 < len(ordered) else None
        valid_to = to_naive_utc(decision_versions.start(after)) if after else None
        record = svc.parse_record_json(r.record_json)
        status: Any = UNSET
        if stamp.record_id == chosen and r.status != "active":
            status = "active"
            record = {**record, "revision": ordinal + 1}
        elif stamp.record_id != chosen and r.status == "active":
            status = "superseded"
        if status is UNSET and _same_time(r.valid_to, valid_to):
            continue
        changes[stamp.record_id] = RecordChange(
            record, read_version=r.version, valid_to=valid_to, status=status
        )
    return chosen, changes


async def key_edges(org: str, key: MemoryKey, memory_id: str | None) -> list[LineageEdge]:
    """The edges of the decision `key` written for its current row `memory_id`
    (`lineage.own_edges`: an earlier incarnation's edge is no source of it), in every
    state: what a placement folds and a retire counts as the decision's other sources."""
    with decision_reads(), own_write_reads():
        edges = (await decision_sources.edges_of_decisions(org, [key])).get(key, [])
    return own_edges(memory_id, edges)


async def held_versions(org: str, namespace: str, key: str) -> list[KindRecord]:
    """The extractor's held versions of `key`: its active and superseded records, those a
    retire may tombstone."""
    return (await held_versions_by_key(org, namespace, [key])).get(key, [])


async def held_versions_by_key(
    org: str, namespace: str, keys: Collection[str]
) -> dict[str, list[KindRecord]]:
    """The extractor's held versions of each of `keys`, oldest first, by key: one keyed
    read."""
    with decision_reads(), own_write_reads():
        held = await records.kind_record_history(
            org, namespace, SCHEMA_NAME, [(key, *EXTRACTOR_WRITER) for key in keys]
        )
    out: dict[str, list[KindRecord]] = {}
    for r in held:
        if r.identity == EXTRACTOR_WRITER:
            out.setdefault(r.memory_key, []).append(r)
    return out


async def retire_versions(
    org: str,
    namespace: str,
    key: str,
    record_ids: Collection[str],
    *,
    move_row: bool = True,
    purging: Collection[str] = (),
    label: LabelSet | None = None,
    row: object | None = None,
) -> str | None:
    """Tombstone the versions `record_ids` of `key` (no scrub: the history keeps them),
    which no live or kept edge supports any more and no person stood behind, and settle
    the rest in the same restamp: the version said latest is the active record, stamped
    with the key's ordinal + 1 when it was not active, the intervals re-tiled by said
    time, so a version gone from the middle leaves no world-time gap, and the memory row
    states it with its people tags (with `label`, the one a derivation leg computed for
    it), or keeps its text when `move_row` is False (a person or a process stands behind
    it). `purging` names the versions the caller purges once this returns: they are left
    out of the settle, each with an empty interval and an active one superseded, and the
    ordinal is read while their records stand, so it never falls back to a revision one
    of them holds. A settle that writes leaves a `decision.version` audit row, with the
    label of `row`, the decision's row the caller read, when it gives one
    (`audit_version`). Answers the current record id; None, with nothing written, when no
    version would remain: the caller deletes the row. A row left stating nothing keeps no
    vector of the text it stated (`_retire_emptied`)."""
    held = await held_versions(org, namespace, key)
    with own_write_reads():
        history = await records.held_decision_record_history(org, namespace, [key])
    ordinal = history[key].ordinal if key in history else 0
    chosen, changes = settled_changes(held, set(record_ids), ordinal=ordinal, purging=set(purging))
    if chosen is None:
        return None
    if changes:
        landed = await restamp_records(org, namespace, SCHEMA_NAME, key, changes)
        swaps = any(c.status is not UNSET for c in changes.values())
        if swaps and landed < len(changes):
            raise PreconditionFailedError(
                f"decision {key!r} changed while its versions were settled; mine it again"
            )
    current = next(r for r in held if r.record_id == chosen)
    record = (
        changes[chosen].record_json
        if chosen in changes
        else svc.parse_record_json(current.record_json)
    )
    # The version current before this settle, whose text the row's names were read from.
    prior = next((r for r in held if r.status == "active"), current)
    # Every settle moves a row left stating another version, so a row write that failed
    # after its restamp is made on the next one.
    moved = move_row and await _move_row(
        org, namespace, key, current, record, svc.parse_record_json(prior.record_json), label
    )
    if changes or moved:
        retired = sorted(rid for rid, c in changes.items() if c.status == "tombstoned")
        subject: dict[str, Any] = {
            "memory_key": key,
            "action": "settled",
            "record_id": chosen,
            "retired_record_ids": retired,
            "row_moved": moved,
        }
        if purging:
            subject["purged_record_ids"] = sorted(set(purging))
        await audit_version(org, namespace, subject, row=row)
    if states_nothing(record):
        await _retire_emptied(org, namespace, key)
    return chosen


async def unmark_source_gone(
    org: str, namespace: str, key: str, edges: Sequence[LineageEdge]
) -> bool:
    """Take the `source_gone` mark off each held version of `key` one of `edges` supports:
    edges turned live again at a document that is back. An insert alone (no scrub), so the
    record-time history keeps the mark, each over the version read. Whether every change
    landed: a record moved since its read leaves the caller's key for its next pass."""
    if not edges:
        return True
    held = await held_versions(org, namespace, key)
    active = next((r.record_id for r in held if r.status == "active"), None)
    changes = {
        r.record_id: RecordChange(
            {k: v for k, v in record.items() if k != "source_gone"}, read_version=r.version
        )
        for r in held
        if (record := svc.parse_record_json(r.record_json)).get("source_gone")
        and any(decision_versions.supports(e, r.record_id, active_id=active) for e in edges)
    }
    if not changes:
        return True
    return await restamp_records(org, namespace, SCHEMA_NAME, key, changes) == len(changes)


async def stamp_said(
    org: str,
    namespace: str,
    key: str,
    record_id: str,
    said_at: datetime,
    *,
    row: object | None = None,
) -> datetime | None:
    """Store a said time (`valid_at`) on the active version `record_id` of `key`, which
    stores none: a decision mined before versions were kept, whose author edge says when
    it was said (`said_at`). Every reader then orders it on the clock a version placed
    beside it is said on. The time stored is never before the start of another held
    version, so the active one stays the one said latest, and the held versions'
    intervals are re-tiled in the same restamp, which leaves a `decision.version` audit
    row with the label of `row`, the decision's row the caller read (`audit_version`).
    Answers the time stored, or its ingest time, which every reader orders it by,
    when another version ingested in the same second orders after it whatever it stores;
    None when the record moved or took a said time since its read."""
    held = await held_versions(org, namespace, key)
    r = next((r for r in held if r.record_id == record_id), None)
    if r is None or r.valid_at is not None or r.status != "active":
        return None
    floor = [decision_versions.start(stamp_of(o)) for o in held if o is not r]
    # Whole seconds, as the record stores it.
    said = max([as_aware_utc(said_at), *floor]).replace(microsecond=0)
    stamped = [o._replace(valid_at=to_naive_utc(said)) if o is r else o for o in held]
    chosen, changes = settled_changes(stamped, (), ordinal=0)
    if chosen != record_id:
        return as_aware_utc(r.created_at)
    mine = changes.get(record_id)
    changes[record_id] = RecordChange(
        svc.parse_record_json(r.record_json),
        read_version=r.version,
        valid_to=UNSET if mine is None else mine.valid_to,
        valid_at=to_naive_utc(said),
    )
    if await restamp_records(org, namespace, SCHEMA_NAME, key, changes) < len(changes):
        return None
    subject = {"memory_key": key, "action": "said_time", "record_id": record_id}
    await audit_version(org, namespace, subject, row=row)
    return said


async def audit_version(
    org: str, namespace: str, subject: dict[str, Any], *, row: object | None = None
) -> None:
    """The hash-only audit row of a write the extractor made to a decision's versions:
    `subject` names the key, the action and the records, never their text. With `row`,
    the decision's row the caller read, the row carries its label beside those the
    request noted (`audit_label.with_labels`), so only a reader of the decision is served
    it, where no note reaches the row too: `loom decisions extract` runs outside any
    request or worker pass, and notes nothing."""
    from server.memory.app.provenance import writer_actor
    from server.observability import audit

    labels = [] if row is None else [audit_label.label_of(row)]
    await audit.emit(
        VERSION_AUDIT,
        org=org,
        namespace=namespace,
        actor=writer_actor("-"),
        subject=audit_label.with_labels(org, namespace, subject, labels),
    )


def _citation(edges: Sequence[LineageEdge], record_id: str) -> str:
    """The citation of the document that stated `record_id`, the version made current:
    its author edge's, else any live or kept edge's that supports it; '' with none."""
    supporting = [
        e
        for e in edges
        if e.state in SUPPORTING_STATES
        and e.source_uri
        and decision_versions.supports(e, record_id, active_id=record_id)
    ]
    supporting.sort(key=lambda e: e.stance not in AUTHOR_STANCES)
    if not supporting:
        return ""
    e = supporting[0]
    return citation_prefix(e.doc_namespace, e.source_uri) + e.section


async def _move_row(
    org: str,
    namespace: str,
    key: str,
    current: KindRecord,
    payload: Mapping[str, Any],
    before: Mapping[str, Any],
    label: LabelSet | None = None,
) -> bool:
    """Write the decision's memory row as the record `current` (its fields `payload`)
    states it, with its people tags and its said time, over the row read, unless the row
    states it already: a row a person deleted stays deleted. The row takes the text of
    `current`, so it stores the stricter of its own class and that record's
    (`decision.kept_class`). It keeps its pin and the names the new text keeps of those
    the text `before` (the version current before) or the row's own text wrote, as
    `decision.rewrite_decision` keeps them: a row an earlier settle's failed write left
    stating a retired version still loses that version's names. It takes `label` joined
    with its own. A record that states nothing, a stripped one waiting for its remaining
    sources, takes an empty row (`_empty_row`). Whether it wrote."""
    from server.memory.app.decision import kept_class, set_decision_row
    from server.memory.app.provenance import carried_pin
    from server.memory.app.write import served_sha256

    ident = extractor_identity(org, namespace)
    row = await get_by_key(ident, key, scope=WHOLE_NAMESPACE, fresh=True, strong=True)
    if row is None:
        return False
    if states_nothing(payload):
        return await _empty_row(row, payload)
    if row.value == memory_value(dict(payload), proposed=PROPOSED_TAG in row.tags):
        return False
    edges = await key_edges(org, (namespace, *EXTRACTOR_WRITER, key), row.memory_id)
    await set_decision_row(
        org=org,
        namespace=namespace,
        agent=ident.agent,
        user_id=ident.user_id,
        session_id=ident.session_id,
        run_id="-",
        key=key,
        payload=payload,
        tags=list(row.tags),
        valid_at=as_aware_utc(current.valid_at),
        files=list(row.files),
        source_class=kept_class(None, row, current),
        source_resource_id=_citation(edges, current.record_id) or row.source_resource_id,
        if_match_sha256=served_sha256(row),
        carried_pin=await carried_pin(row),
        entities=svc.kept_names(
            row.entities,
            [*svc.label_fields(dict(before)), row.value],
            svc.label_fields(dict(payload)),
        ),
        label=label,
    )
    return True


async def _retire_emptied(org: str, namespace: str, key: str) -> None:
    """Retire the vectors older than the decision's emptied row, with tombstones that hold no
    text, so no search finds it by the text it stated. It runs once the settle is written and
    audited, outside the row's commit, so a retirement that fails raises; every settle of a
    stripped current version runs it, so the next one makes it again. A row that states a
    text is left."""
    ident = extractor_identity(org, namespace)
    with decision_reads(), own_write_reads():
        row = await get_by_key(ident, key, scope=WHOLE_NAMESPACE, fresh=True, strong=True)
        if row is not None and row.value == "":
            await retire_vectors_for_keys([(identity_key(row), int(row.version))], bare=True)


async def _empty_row(row: MemoryRow, payload: Mapping[str, Any]) -> bool:
    """The decision's memory row `row` as a revision stating nothing, for the stripped
    record `payload`: content '', nothing read out of a text (names, files, its quote or
    its citation), and the people tags of `payload` in place of the row's, so no
    statement (not even `memory_value`'s "Decided.") is rendered over the empty texts and
    the row stays a decision row its record is read from. Written over the row read, with
    no record check: the record is written apart. Whether it wrote: False when the row is
    empty already."""
    if row.value == "":
        return False
    people = people_tags(read_people(dict(payload), writer_agent=EXTRACTOR_AGENT))
    tags = [*(t for t in row.tags or () if not t.lower().startswith(PEOPLE_FAMILY)), *people]
    empty = build_revision_row(
        row,
        {
            "value": serialize_value(""),
            "value_json": "{}",
            "content_sha256": sha256_value(""),
            "version": version_over(row, next_version()),
            "updated_at": written_now(),
            "tags": tags,
            "entities": [],
            "concepts": [],
            "files": [],
        },
    )
    await insert_versions_over_heads([empty], [row], exact=True)
    return True


__all__ = [
    "ROW_REFUSALS",
    "VERSION_AUDIT",
    "audit_version",
    "extractor_identity",
    "held_versions",
    "held_versions_by_key",
    "key_edges",
    "retire_versions",
    "row_refusal",
    "settled_changes",
    "stamp_said",
    "unmark_source_gone",
]
