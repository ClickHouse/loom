"""A decision key's versions: their order, which one is current, which lineage edges
support each, and a version as the version reader serves it
(docs/architecture/decision-lineage.md, Versions and their sources). Pure: no I/O."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from server.memory.domain.decision_people import People
from server.memory.domain.lineage import LineageEdge, Quote


@dataclass(frozen=True, slots=True)
class VersionStamp:
    record_id: str
    said_at: datetime | None  # None when the record stores no said time
    ingested_at: datetime


def _order(stamp: VersionStamp) -> tuple[datetime, datetime]:
    return (stamp.said_at or stamp.ingested_at, stamp.ingested_at)


def oldest_first(stamps: Sequence[VersionStamp]) -> list[VersionStamp]:
    """`stamps` oldest first: by said time (its ingest time for a version that stores
    none), then by ingest time, the order the key's record history reads its records in."""
    return sorted(stamps, key=_order)


def current(stamps: Sequence[VersionStamp], *, active_id: str | None) -> str | None:
    """The record id of the version the key serves: its active record, as the record
    history answers it; else the version said latest, ingest time breaking ties; None for
    none."""
    if active_id is not None:
        return active_id
    placed = oldest_first(stamps)
    return placed[-1].record_id if placed else None


def supports(edge: LineageEdge, record_id: str, *, active_id: str | None) -> bool:
    """Whether `edge` supports the version `record_id`: it names it in its record ids or on
    a quote, or names none at all (an edge written before versions were tagged) and the
    version is the key's active one."""
    tagged = {*edge.record_ids, *(q.record_id for q in edge.quotes if q.record_id)}
    if tagged:
        return record_id in tagged
    return record_id == active_id


@dataclass(frozen=True, slots=True)
class EdgeRead:
    doc_namespace: str
    source_uri: str
    origin: str
    state: str
    scope: str
    stance: str
    said_at: datetime | None
    speaker: str
    speaker_keys: tuple[str, ...]
    quotes: tuple[Quote, ...]  # each with the version it supports, when tagged
    record_ids: tuple[str, ...]  # () on an edge written before versions were tagged


@dataclass(frozen=True, slots=True)
class VersionRead:
    version_id: str  # the record id
    said_at: datetime | None
    ingested_at: datetime
    status: str  # active | superseded | pending (a proposal)
    current: bool
    texts: Mapping[str, str]  # scenario, reasoning, outcome, alternatives
    people: People
    edges: tuple[EdgeRead, ...]
    # The memory row versions that hold its text; () for a version no row stated.
    memory_versions: tuple[int, ...]
    source_gone: bool = False
    scrubbed: bool = False
    proposal: bool = False  # a pending proposal, listed after the versions
