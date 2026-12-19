"""A decision key's versions: which one is current, and which lineage edges support each
(docs/architecture/decision-lineage.md, Versions and their sources). Pure: no I/O."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from server.memory.domain.lineage import LineageEdge

# The statuses of a version that may be current: a rejected or retired one never is.
STANDING: tuple[str, ...] = ("active", "superseded")


@dataclass(frozen=True, slots=True)
class VersionStamp:
    record_id: str
    said_at: datetime | None  # None for a version written before said times: oldest
    ingested_at: datetime


def _order(stamp: VersionStamp) -> tuple[bool, datetime, datetime]:
    said = stamp.said_at or stamp.ingested_at
    return (stamp.said_at is not None, said, stamp.ingested_at)


def place(stamps: Sequence[VersionStamp]) -> list[VersionStamp]:
    """`stamps` oldest first: by said time (a version with none before every one with
    one), then by ingest time."""
    return sorted(stamps, key=_order)


def current(stamps: Sequence[VersionStamp]) -> str | None:
    """The record id of the version said latest, ingest time breaking ties; None for
    none."""
    placed = place(stamps)
    return placed[-1].record_id if placed else None


def supports(edge: LineageEdge, record_id: str, *, active_id: str | None) -> bool:
    """Whether `edge` supports the version `record_id`: it names it in its record ids or on
    a quote, or names none at all (an edge written before versions were tagged) and the
    version is the key's active one."""
    tagged = {*edge.record_ids, *(q.record_id for q in edge.quotes if q.record_id)}
    if tagged:
        return record_id in tagged
    return record_id == active_id
