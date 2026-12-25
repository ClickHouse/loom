"""The version reader: every stored version of a decision key with its lineage edges, its
texts and statement, its people fields and the memory versions that hold its text, over
the shipped reads (docs/architecture/decision-lineage.md, Versions and their sources).

A key's versions are its writer's active and superseded records; its writer is the one
whose record is active, so a key no active record holds answers none. A version's said
time is its record's `valid_at`; versions are listed by said time (the write time of one
that stores none), then write time, and the current version is the active record, as the
key's record history answers it. Every statement runs as a decision statement
(`ch.decision_reads`), the independent reads of a page at once."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, NamedTuple

from server.core.ch import decision_reads
from server.core.datetimes import as_aware_utc
from server.core.hashing import sha256_value
from server.memory.app.decisions import parse_record_json
from server.memory.domain import decision_versions
from server.memory.domain.decision_people import People, read_people
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.decision_statement import memory_value
from server.memory.domain.lineage import LineageEdge, MemoryKey, Quote
from server.memory.domain.redaction_lineage import RecordStamp, Version, versions_of_records
from server.memory.store import decision_proposals, decision_sources, records
from server.memory.store.decision_proposals import Proposal
from server.memory.store.records import KindRecord

# not a setting: the keys one round of reads binds
KEYS_PAGE: Final = 1_000
TEXT_FIELDS: Final = ("scenario", "reasoning", "outcome", "alternatives")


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
    # The memory row versions that hold its text, ascending; () for a version no row stated.
    memory_versions: tuple[int, ...]
    # The actor of its first memory version; '' for a version no row stated.
    changed_by: str = ""
    # The version as its memory row states it (`stated_value`); '' for a pending proposal.
    statement: str = ""
    source_gone: bool = False
    scrubbed: bool = False
    proposal: bool = False  # a pending proposal, listed after the versions


def _edge(e: LineageEdge) -> EdgeRead:
    return EdgeRead(
        doc_namespace=e.doc_namespace,
        source_uri=e.source_uri,
        origin=e.origin,
        state=e.state,
        scope=e.scope,
        stance=e.stance,
        said_at=e.said_at,
        speaker=e.speaker,
        speaker_keys=e.speaker_keys,
        quotes=e.quotes,
        record_ids=e.record_ids,
    )


def _texts(record: Mapping[str, Any]) -> dict[str, str]:
    return {f: str(record.get(f) or "") for f in TEXT_FIELDS}


def stated_value(record: Mapping[str, Any], held: Sequence[str], *, proposed: bool) -> str:
    """A version's text as its memory row states it: `memory_value` of its whole record,
    decided or proposed as the newest of the content hashes of its memory versions (`held`,
    ascending) has it, since the stage rides the row's tag and not the record. A version no
    row states takes the stage of the decision's live row (`proposed`)."""
    decided, as_proposed = memory_value(dict(record)), memory_value(dict(record), proposed=True)
    forms = {sha256_value(decided): decided, sha256_value(as_proposed): as_proposed}
    live = as_proposed if proposed else decided
    return next((forms[h] for h in reversed(held) if h in forms), live)


def key_versions(
    writer_agent: str,
    held: Sequence[KindRecord],
    edges: Sequence[LineageEdge],
    history: Sequence[Version],
    first: Mapping[str, int],
    *,
    proposed: bool = False,
) -> list[VersionRead]:
    """One key's versions, oldest first: its writer's `held` records (active and
    superseded, as `records.kind_record_history` reads them), the `edges` of the key, the
    key's memory `history` of that writer, with each version's actor and content hash, and
    each record's first version (`first`; its stored one when the history holds none).
    `proposed`: the writer's live row is a proposed decision."""
    stamps = [
        decision_versions.VersionStamp(
            r.record_id, as_aware_utc(r.valid_at), as_aware_utc(r.created_at)
        )
        for r in held
    ]
    active = next((r.record_id for r in held if r.status == "active"), None)
    current = decision_versions.current(stamps, active_id=active)
    held_versions = versions_of_records(
        history,
        [
            RecordStamp(r.record_id, first.get(r.record_id, r.version), r.record_json, SCHEMA_NAME)
            for r in held
        ],
    )
    by_id = {r.record_id: r for r in held}
    by_version = {v.version: v for v in history}
    out = []
    for stamp in decision_versions.oldest_first(stamps):
        r = by_id[stamp.record_id]
        record = parse_record_json(r.record_json)
        stated = held_versions.get(r.record_id, ())
        out.append(
            VersionRead(
                version_id=r.record_id,
                said_at=stamp.said_at,
                ingested_at=stamp.ingested_at,
                status=r.status,
                current=r.record_id == current,
                texts=_texts(record),
                people=read_people(record, writer_agent=writer_agent),
                edges=tuple(
                    _edge(e)
                    for e in edges
                    if decision_versions.supports(e, r.record_id, active_id=active)
                ),
                memory_versions=stated,
                changed_by=by_version[stated[0]].actor if stated else "",
                statement=stated_value(
                    record, [by_version[v].content_sha256 for v in stated], proposed=proposed
                ),
                source_gone=bool(record.get("source_gone")),
                scrubbed=bool(record.get("scrubbed")),
            )
        )
    return out


def proposal_version(p: Proposal, writer_agent: str) -> VersionRead:
    """A pending proposal as a version entry, with its source as its one edge."""
    record = parse_record_json(p.record_json)
    return VersionRead(
        version_id=p.proposal_id,
        said_at=p.said_at,
        ingested_at=p.created_at,
        status=p.state,
        current=False,
        texts=_texts(record),
        people=read_people(record, writer_agent=writer_agent),
        edges=(
            EdgeRead(
                doc_namespace=p.doc_namespace,
                source_uri=p.source_uri,
                origin="",
                state=p.state,
                scope=str(record.get("scope") or ""),
                stance="",
                said_at=p.said_at,
                speaker="",
                speaker_keys=(),
                quotes=p.quotes,
                record_ids=(),
            ),
        ),
        memory_versions=(),
        proposal=True,
    )


class KeyVersions(NamedTuple):
    """A key's versions and the identity of the writer whose records they are."""

    writer: tuple[str, str, str]  # (agent, user_id, session_id)
    versions: list[VersionRead]


async def versions(
    org: str, namespace: str, keys: Sequence[str], *, with_proposals: bool = False
) -> dict[str, list[VersionRead]]:
    """Every stored version of each of `keys` held by an active decision record, oldest
    first, keys in batches of `KEYS_PAGE`; with `with_proposals`, the key's pending
    proposals after them. A key with no active record is absent."""
    read = await versions_with_writer(org, namespace, keys, with_proposals=with_proposals)
    return {k: kv.versions for k, kv in read.items()}


async def versions_with_writer(
    org: str, namespace: str, keys: Sequence[str], *, with_proposals: bool = False
) -> dict[str, KeyVersions]:
    """`versions`, each key's with the identity of its active record's writer."""
    out: dict[str, KeyVersions] = {}
    wanted = sorted(set(keys))
    with decision_reads():
        for start in range(0, len(wanted), KEYS_PAGE):
            out |= await _page(org, namespace, wanted[start : start + KEYS_PAGE], with_proposals)
    return out


async def _pending(
    org: str, namespace: str, keys: list[str], wanted: bool
) -> dict[str, list[Proposal]]:
    return await decision_proposals.pending_of(org, namespace, keys) if wanted else {}


async def _page(
    org: str, namespace: str, keys: list[str], with_proposals: bool
) -> dict[str, KeyVersions]:
    active = await records.active_decision_records(org, namespace, keys)
    writers = {r.memory_key: r.identity for r in active}
    if not writers:
        return {}
    proposed = {r.memory_key for r in active if r.proposed}
    named = sorted(writers)
    member: list[MemoryKey] = [(namespace, *writers[k], k) for k in named]
    held, edges, histories, first, proposals = await asyncio.gather(
        records.kind_record_history(org, namespace, SCHEMA_NAME, [(k, *writers[k]) for k in named]),
        decision_sources.edges_of_decisions(org, member),
        records.writer_versions(org, namespace, [(*writers[k], k) for k in named]),
        records.first_versions(org, namespace, SCHEMA_NAME, named),
        _pending(org, namespace, named, with_proposals),
    )
    by_key: dict[str, list[KindRecord]] = {}
    for r in held:
        if r.identity == writers[r.memory_key]:
            by_key.setdefault(r.memory_key, []).append(r)
    out: dict[str, KeyVersions] = {}
    for k in named:
        agent, user_id, session_id = writers[k]
        read = key_versions(
            agent,
            by_key.get(k, []),
            edges.get((namespace, agent, user_id, session_id, k), []),
            histories.get(k, []),
            first,
            proposed=k in proposed,
        )
        read += [
            proposal_version(p, agent) for p in proposals.get(k, []) if p.key[1:4] == writers[k]
        ]
        out[k] = KeyVersions(writers[k], read)
    return out
