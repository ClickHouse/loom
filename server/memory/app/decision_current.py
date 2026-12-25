"""The current version of a mined decision (docs/architecture/decision-lineage.md, Versions
and scopes): the version said latest among those still held is the key's active record,
its memory row states it, and the held versions' intervals tile by said time.

The caller holds the decision's review lease (`decision_review.review_lease`), as the
placement of a mined candidate, the per-edge retire and a privacy purge do: the lease is
not re-entrant, so these functions never take it. Every read a write is built from runs
with the write's own consistency (`ch.own_write_reads`)."""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from typing import Any, Final

from server.core.ch import own_write_reads
from server.core.datetimes import as_aware_utc, to_naive_utc
from server.core.errors import PreconditionFailedError
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import decisions as svc
from server.memory.app.records import UNSET, RecordChange, restamp_records
from server.memory.domain import decision_versions
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.decision_versions import VersionStamp
from server.memory.domain.lineage import EXTRACTOR_AGENT, LineageEdge, citation_prefix
from server.memory.domain.provenance import is_declarable
from server.memory.store import Identity, KindRecord, decision_sources, get_by_key, records

log = logging.getLogger(__name__)

EXTRACTOR_IDENTITY: Final = (EXTRACTOR_AGENT, "-", "-")
# The stances of an edge whose document stated a version: its citation is the row's.
_AUTHORS: Final = ("states", "changes")


def _stamp(r: KindRecord) -> VersionStamp:
    return VersionStamp(r.record_id, as_aware_utc(r.valid_at), as_aware_utc(r.created_at))


def _same_time(a: datetime | None, b: datetime | None) -> bool:
    if a is None or b is None:
        return a is b
    return as_aware_utc(a) == as_aware_utc(b)


def settled_changes(
    held: Sequence[KindRecord],
    retire: Collection[str],
    *,
    ordinal: int,
    floor: int,
) -> tuple[str | None, dict[str, RecordChange]]:
    """The current record id and the changes that settle a key's `held` versions (active
    and superseded) once `retire` is tombstoned: the version said latest (ingest time
    breaking ties) becomes active and takes the revision max(`floor`, `ordinal`) + 1
    when it was not active, an active one it replaces is superseded, and each remaining
    version's `valid_to` becomes the next one's start, None for the latest. A change is
    made only where a value moves. None and no change when no version would remain."""
    left = [r for r in held if r.record_id not in retire]
    if not left:
        return None, {}
    ordered = decision_versions.oldest_first([_stamp(r) for r in left])
    by_id = {r.record_id: r for r in held}
    chosen = ordered[-1].record_id
    changes: dict[str, RecordChange] = {}
    for rid in sorted(set(retire) & by_id.keys()):
        r = by_id[rid]
        changes[rid] = RecordChange(
            svc.parse_record_json(r.record_json), read_version=r.version, status="tombstoned"
        )
    for n, stamp in enumerate(ordered):
        r = by_id[stamp.record_id]
        after = ordered[n + 1] if n + 1 < len(ordered) else None
        valid_to = to_naive_utc(decision_versions.start(after)) if after else None
        record = svc.parse_record_json(r.record_json)
        status: Any = UNSET
        if stamp.record_id == chosen and r.status != "active":
            status = "active"
            record = {**record, "revision": max(floor, ordinal) + 1}
        elif stamp.record_id != chosen and r.status == "active":
            status = "superseded"
        if status is UNSET and _same_time(r.valid_to, valid_to):
            continue
        changes[stamp.record_id] = RecordChange(
            record, read_version=r.version, valid_to=valid_to, status=status
        )
    return chosen, changes


async def recompute(org: str, namespace: str, key: str, *, floor: int = 0) -> str | None:
    """Make the version said latest among the extractor's held versions of `key` the
    active record, stamped with the revision max(`floor`, the key's ordinal) + 1 when it
    was not active (`floor`: an ordinal a caller read before deleting records), move the
    memory row to it with its people tags when it changes, and re-tile the remaining
    versions' intervals by said time, so a version gone from the middle leaves no
    world-time gap. Answers the current record id; None with no version left, where the
    caller runs the whole-row path."""
    return await _settle(org, namespace, key, (), floor=floor)


async def retire_versions(
    org: str, namespace: str, key: str, record_ids: Collection[str]
) -> str | None:
    """Tombstone the versions `record_ids` of `key` (no scrub: the history keeps them),
    which no live or kept edge supports any more and no person stood behind, and settle
    the rest as `recompute` does, in one restamp. Answers the current record id; None,
    with nothing written, when no version would remain: the caller deletes the row."""
    return await _settle(org, namespace, key, set(record_ids), floor=0)


async def _settle(
    org: str, namespace: str, key: str, retire: Collection[str], *, floor: int
) -> str | None:
    with own_write_reads():
        held = [
            r
            for r in await records.kind_record_history(
                org, namespace, SCHEMA_NAME, [(key, *EXTRACTOR_IDENTITY)]
            )
            if r.identity == EXTRACTOR_IDENTITY
        ]
        history = await records.held_decision_record_history(org, namespace, [key])
    ordinal = history[key].ordinal if key in history else 0
    was = next((r.record_id for r in held if r.status == "active"), None)
    chosen, changes = settled_changes(held, retire, ordinal=ordinal, floor=floor)
    if chosen is None:
        return None
    if changes:
        landed = await restamp_records(org, namespace, SCHEMA_NAME, key, changes)
        swaps = any(c.status is not UNSET for c in changes.values())
        if swaps and landed < len(changes):
            raise PreconditionFailedError(
                f"decision {key!r} changed while its versions were settled; mine it again"
            )
    if chosen != was:
        record = changes[chosen].record_json if chosen in changes else {}
        current = next(r for r in held if r.record_id == chosen)
        await _move_row(org, namespace, key, current, record)
    return chosen


def _citation(edges: Sequence[LineageEdge], record_id: str) -> str:
    """The citation of the document that stated `record_id`: its author edge's, else any
    live or kept edge's that supports it; '' with none."""
    supporting = [
        e
        for e in edges
        if e.state in ("live", "kept") and record_id in e.record_ids and e.source_uri
    ]
    supporting.sort(key=lambda e: e.stance not in _AUTHORS)
    if not supporting:
        return ""
    e = supporting[0]
    return citation_prefix(e.doc_namespace, e.source_uri) + e.section


async def _move_row(
    org: str, namespace: str, key: str, current: KindRecord, record: Mapping[str, Any]
) -> None:
    """Write the decision's memory row as the record `current` states it, with its people
    tags and its said time, over the row read: a row a person deleted stays deleted."""
    from server.memory.app.decision import set_decision_row
    from server.memory.app.write import served_sha256

    agent, user_id, session_id = EXTRACTOR_IDENTITY
    ident = Identity(
        org=org, namespace=namespace, agent=agent, user_id=user_id, session_id=session_id
    )
    row = await get_by_key(ident, key, scope=WHOLE_NAMESPACE, fresh=True, strong=True)
    if row is None:
        return
    payload = dict(record) or svc.parse_record_json(current.record_json)
    with own_write_reads():
        edges = (
            await decision_sources.edges_of_decisions(
                org, [(namespace, agent, user_id, session_id, key)]
            )
        ).get((namespace, agent, user_id, session_id, key), [])
    await set_decision_row(
        org=org,
        namespace=namespace,
        agent=agent,
        user_id=user_id,
        session_id=session_id,
        run_id="-",
        key=key,
        payload=payload,
        tags=list(row.tags),
        valid_at=as_aware_utc(current.valid_at),
        files=list(row.files),
        source_class=row.source_class if is_declarable(row.source_class) else None,
        source_resource_id=_citation(edges, current.record_id) or row.source_resource_id,
        if_match_sha256=served_sha256(row),
        pinned=row.pinned,
    )


__all__ = ["recompute", "retire_versions", "settled_changes"]
