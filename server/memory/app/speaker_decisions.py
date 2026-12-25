"""The decisions mined from meetings and chats that quote or name one person: what a
person preview lists and a person erasure judges, version by version
(docs/architecture/speaker-erasure.md, "Decisions version by version").

A version (or a pending proposal) quotes the person when, through a source the erasure
removes the person's words from, one of its quotes is a turn of theirs at the revision
read, a quote names one of their labels as its speaker, the source's speaker keys hold one
of the person's keys, or any of its texts holds a run of the person's words
(`speaker_match.quotes_person`). It names them when its owner or decision maker holds one
of the person's keys, or, not quoting, a text or a quoted name names them
(`speaker_match.names_person`). A decision whose current version quotes the person is
`quoting`; one named in any version, or by a stored record holding one of their keys, is
`naming`; one only an earlier version or a pending proposal quotes is `scrub_only`.
Decisions copied into other namespaces are found too: the caller decides which it may
list.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Final, Literal

from server.core import pg
from server.core.ch import decision_reads
from server.erasure.domain.person_hash import Needles
from server.erasure.domain.speaker_match import names_person, quotes_person
from server.knowledge.domain.discussion import normalize_name
from server.memory.app import curation, decision_purge, decision_versions_read
from server.memory.app import records as record_writes
from server.memory.app.decision_lineage import frozen_by, served
from server.memory.app.decision_versions_read import VersionRead
from server.memory.app.decisions import parse_record_json
from server.memory.domain import decision_versions
from server.memory.domain.decision_people import People
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.decision_statement import alternatives
from server.memory.domain.lineage import (
    DISCUSSION_ORIGINS,
    ERASURE_CAUSE,
    EXTRACTOR_AGENT,
    LineageEdge,
    MemoryKey,
    Quote,
)
from server.memory.domain.trust import row_content_sha256
from server.memory.store import (
    MemoryRow,
    find_history_target,
    insert_versions_over_heads,
    memory_rows_by_identity_keys,
    pg_memory,
    records,
)
from server.memory.store import decision_purge as purge_store
from server.memory.store import decision_sources as store
from server.memory.store.decision_purge import REF_FIELDS, SCRUBBED_FIELDS, HeldRecord, person_tags
from server.memory.store.pg_memory import AdmissionContendedError
from server.memory.store.rows import build_memory_version_row, next_version, version_over
from server.settings import settings

log = logging.getLogger(__name__)

_SERVED_EDGES = ("live", "kept")
_EPOCH = datetime(1970, 1, 1)
OUTCOME_CHARS = 200  # not a setting: wire contract of a listed outcome


@dataclass(frozen=True, slots=True)
class FoundDecision:
    key: MemoryKey  # (namespace, agent, user_id, session_id, memory_key)
    memory_id: str
    outcome: str  # the first OUTCOME_CHARS characters
    source_uri: str
    frozen_by: str  # why the row stays when its document leaves, '' when it does not
    quoting: bool  # its current version quotes the person, as far as this page tells
    naming: bool  # its current version does not quote them, and a version names them
    # The addresses of the judged documents its served edges cite: its own sources there.
    sources: tuple[str, ...] = ()
    # The record and proposal ids of its versions this page's documents quote the person in.
    quoted: frozenset[str] = frozenset()
    # False for a decision with no record version, judged on its row's record alone.
    versioned: bool = True


def _texts(record: dict[str, object], edges: Sequence[LineageEdge]) -> list[str]:
    """Every text of a decision a run of words may sit in: its record's fields and the
    quotes of its edges."""
    fields = [str(record.get(k) or "") for k in ("scenario", "reasoning", "outcome")]
    fields += alternatives(dict(record)) + [str(record.get("decision_maker") or "")]
    fields += [q.text for e in edges for q in e.quotes]
    return [t for t in fields if t.strip()]


def _quotes_turn(
    edges: Sequence[LineageEdge],
    person_labels: Mapping[str, frozenset[str]],
    person_turn_ids: Mapping[str, tuple[int, frozenset[int]]],
) -> bool:
    """A quote that is the person's turn at the revision read, or names their label."""
    for e in edges:
        revision, turns = person_turn_ids.get(e.source_uri, (-1, frozenset()))
        labels = person_labels.get(e.source_uri, frozenset())
        for q in e.quotes:
            if q.turn_id is not None and e.doc_revision == revision and q.turn_id in turns:
                return True
            if q.speaker and normalize_name(q.speaker) in labels:
                return True
    return False


# ---- Judging a decision version by version ----

Judgement = Literal["quoting", "naming", "scrub_only", ""]


@dataclass(frozen=True, slots=True)
class PersonWords:
    """The person's words in the documents of `namespace` one page reads, which the erasure
    removes: address -> their runs of words, their labels, and the revision read with
    their turn ids; and the person's keys."""

    namespace: str
    runs: Mapping[str, Collection[tuple[str, ...]]]
    labels: Mapping[str, frozenset[str]]
    turn_ids: Mapping[str, tuple[int, frozenset[int]]]
    person_keys: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class Cited:
    """One source a version cites: its address, the revision its quotes were read at (None
    for a pending proposal's), its speaker keys, and the quotes supporting the version."""

    namespace: str
    source_uri: str
    revision: int | None
    speaker_keys: tuple[str, ...]
    quotes: tuple[Quote, ...]


def _own_quotes(quotes: Sequence[Quote], version_id: str) -> tuple[Quote, ...]:
    """The quotes supporting `version_id`: those tagged it, and those tagged no version."""
    return tuple(q for q in quotes if not q.record_id or q.record_id == version_id)


def version_texts(v: VersionRead) -> list[str]:
    """Every text of a version a run of words or a name may sit in: its record's texts,
    the quoted names of its owner and decision maker, and the quotes supporting it."""
    people = [r.name for r in (v.people.owner, v.people.decision_maker) if r is not None]
    quotes = [q.text for e in v.edges for q in _own_quotes(e.quotes, v.version_id)]
    return [t for t in [*v.texts.values(), *people, *quotes] if t.strip()]


def quotes(texts: Sequence[str], cited: Sequence[Cited], words: PersonWords) -> bool:
    """Whether a version quotes the person through one of `cited` the erasure removes
    their words from (a source of `words`): a quote is their turn at the revision read or
    names one of their labels, the source's speaker keys hold one of their keys, or a text
    holds one of their runs of words there. Another of the person's items never counts."""
    erased = [c for c in cited if c.namespace == words.namespace and c.source_uri in words.runs]
    for c in erased:
        revision, turns = words.turn_ids.get(c.source_uri, (-1, frozenset()))
        labels = words.labels.get(c.source_uri, frozenset())
        for q in c.quotes:
            if q.turn_id is not None and c.revision == revision and q.turn_id in turns:
                return True
            if q.speaker and normalize_name(q.speaker) in labels:
                return True
        if words.person_keys.intersection(c.speaker_keys):
            return True
    runs = set().union(*(words.runs[c.source_uri] for c in erased)) if erased else set()
    return quotes_person(texts, runs)


def links(people: People, person_keys: Collection[str]) -> bool:
    """Whether the owner or the decision maker holds one of the person's keys."""
    return any(
        ref is not None and not set(person_keys).isdisjoint(ref.keys)
        for ref in (people.owner, people.decision_maker)
    )


@dataclass(frozen=True, slots=True)
class Verdict:
    """One version or pending proposal of a decision, as the erasure judges it."""

    version_id: str
    quotes: bool
    names: bool  # by key, or, not quoting, by a text or a quoted name
    links: bool  # by key
    current: bool = False
    proposal: bool = False
    memory_versions: tuple[int, ...] = ()


def verdict(
    v: VersionRead, *, quoted: bool, person_keys: Collection[str], needles: Needles
) -> Verdict:
    """`v` judged: `quoted` says whether it quotes the person (`quotes`)."""
    linked = links(v.people, person_keys)
    named = linked or (not quoted and names_person(version_texts(v), needles))
    return Verdict(
        v.version_id,
        quotes=quoted,
        names=named,
        links=linked,
        current=v.current,
        proposal=v.proposal,
        memory_versions=v.memory_versions,
    )


def judge(verdicts: Sequence[Verdict], *, held: bool) -> Judgement:
    """A decision's judgement: `quoting` when its current version quotes the person;
    else `naming` when a stored record holds one of their keys (`held`) or any version or
    proposal names them; else `scrub_only` when an earlier version or a proposal quotes
    them; else '' (untouched). Naming is judged before an earlier version's quote, so a
    decision one run keeps is never purged by the next: the scrub and the clear never make
    a version quote or name the person."""
    current = next((v for v in verdicts if v.current), None)
    earlier = [v for v in verdicts if not v.current]
    if current is not None and current.quotes:
        return "quoting"
    if held or any(v.names for v in verdicts):
        return "naming"
    if any(v.quotes for v in earlier):
        return "scrub_only"
    return ""


@dataclass(frozen=True, slots=True)
class Judged:
    """A decision's judgement and what keeping it changes: each earlier version that
    quotes the person (record id -> the memory versions holding its text), each pending
    proposal that quotes or links them, and whether a stored record holds their keys."""

    judgement: Judgement
    by_field: bool = False  # a stored record or a pending proposal links the person
    scrub: Mapping[str, tuple[int, ...]] = field(default_factory=dict)
    proposals: tuple[str, ...] = ()
    clear: bool = False


def outcome(verdicts: Sequence[Verdict], *, held: bool) -> Judged:
    proposals = tuple(v.version_id for v in verdicts if v.proposal and (v.quotes or v.links))
    return Judged(
        judge(verdicts, held=held),
        by_field=held or any(v.links for v in verdicts if v.proposal),
        scrub={
            v.version_id: v.memory_versions
            for v in verdicts
            if v.quotes and not v.current and not v.proposal
        },
        proposals=proposals,
        clear=held,
    )


def _cited(v: VersionRead, edges: Sequence[LineageEdge], active_id: str | None) -> list[Cited]:
    """The sources `v` cites among `edges` (a proposal: its own source)."""
    if v.proposal:
        return [
            Cited(e.doc_namespace, e.source_uri, None, e.speaker_keys, e.quotes) for e in v.edges
        ]
    return [
        Cited(
            e.doc_namespace,
            e.source_uri,
            e.doc_revision,
            e.speaker_keys,
            _own_quotes(e.quotes, v.version_id),
        )
        for e in edges
        if decision_versions.supports(e, v.version_id, active_id=active_id)
    ]


def quoted_ids(
    versions: Sequence[VersionRead], edges: Sequence[LineageEdge], words: PersonWords
) -> frozenset[str]:
    """The record and proposal ids of `versions` that quote the person through the page's
    `edges` (the key's edges from the documents of `words`)."""
    active = next((v.version_id for v in versions if v.status == "active"), None)
    return frozenset(
        v.version_id for v in versions if quotes(version_texts(v), _cited(v, edges, active), words)
    )


def judged_versions(
    versions: Sequence[VersionRead],
    quoted: Collection[str],
    *,
    held: bool,
    person_keys: Collection[str],
    needles: Needles,
) -> Judged:
    """A decision judged over its `versions` (pending proposals included), `quoted` naming
    the ids that quote the person on any page."""
    return outcome(
        [
            verdict(v, quoted=v.version_id in quoted, person_keys=person_keys, needles=needles)
            for v in versions
        ],
        held=held,
    )


async def _rows(org: str, keys: Collection[MemoryKey]) -> dict[MemoryKey, MemoryRow]:
    found = await memory_rows_by_identity_keys([(org, *k) for k in keys])
    return {k6[1:]: row for k6, row in found.items() if served(row)}


async def find_decisions(
    org: str,
    doc_namespace: str,
    runs: Mapping[str, set[tuple[str, ...]]],
    *,
    person_labels: Mapping[str, frozenset[str]],
    person_turn_ids: Mapping[str, tuple[int, frozenset[int]]],
    needles: Needles,
    person_keys: Collection[str] = (),
) -> list[FoundDecision]:
    """The served decisions mined from the documents of `runs` (address -> the person's
    runs of words in it) that this page finds quoting the person in a version or a pending
    proposal, or that name them in one, each with the ids quoting here (`quoted`): a caller
    judges a decision once over every page's ids (`judged_versions`). One edge read, one
    row read, then per namespace of the decisions one record read, one version read and
    one author read."""
    words = PersonWords(doc_namespace, runs, person_labels, person_turn_ids, frozenset(person_keys))
    by_key: dict[MemoryKey, list[LineageEdge]] = defaultdict(list)
    for e in await store.edges_of_documents(org, doc_namespace, sorted(runs)):
        if e.state in _SERVED_EDGES:
            by_key[e.key].append(e)
    if not by_key:
        return []
    rows = await _rows(org, by_key)
    by_ns: dict[str, list[MemoryKey]] = defaultdict(list)
    for k in rows:
        by_ns[k[0]].append(k)
    found: list[FoundDecision] = []
    for ns, keys in sorted(by_ns.items()):
        names = sorted({k[4] for k in keys})
        active = await records.active_decision_records(org, ns, names)
        record_of = {(r.memory_key, *r.identity): parse_record_json(r.record_json) for r in active}
        read = await decision_versions_read.versions(org, ns, names, with_proposals=True)
        authors = await store.content_authors(
            org, ns, [(rows[k].memory_key, row_content_sha256(rows[k])) for k in keys]
        )
        for k in sorted(keys):
            found.extend(
                _judged(
                    k,
                    rows[k],
                    record_of.get((k[4], k[1], k[2], k[3]), {}),
                    by_key[k],
                    authors.get(k[4]),
                    read.get(k[4], []),
                    words,
                    needles,
                )
            )
    return found


def _judged(
    key: MemoryKey,
    row: MemoryRow,
    record: dict[str, object],
    edges: Sequence[LineageEdge],
    author: str | None,
    versions: Sequence[VersionRead],
    words: PersonWords,
    needles: Needles,
) -> list[FoundDecision]:
    if versions:
        quoted = quoted_ids(versions, edges, words)
        judgement = judged_versions(
            versions, quoted, held=False, person_keys=words.person_keys, needles=needles
        ).judgement
    else:
        # No record version to judge: the row's record and every edge, as one version.
        texts = _texts(record, edges)
        cited = [
            Cited(e.doc_namespace, e.source_uri, e.doc_revision, e.speaker_keys, e.quotes)
            for e in edges
        ]
        hit = quotes(texts, cited, words)
        quoted = frozenset({""}) if hit else frozenset()
        judgement = "quoting" if hit else "naming" if names_person(texts, needles) else ""
    if not (quoted or judgement):
        return []
    edge = next((e for e in edges if e.state == "kept"), edges[0])
    outcome_text = str(record.get("outcome") or "") or _value_text(row)
    return [
        FoundDecision(
            key=key,
            memory_id=row.memory_id,
            outcome=outcome_text[:OUTCOME_CHARS],
            source_uri=edge.source_uri,
            frozen_by=frozen_by(row, edge, content_author=author),
            quoting=judgement == "quoting",
            naming=judgement == "naming",
            sources=tuple(sorted({e.source_uri for e in edges})),
            quoted=quoted,
            versioned=bool(versions),
        )
    ]


async def texts_of(org: str, keys: Collection[MemoryKey]) -> dict[MemoryKey, list[str]]:
    """key -> every text of each served decision of `keys` a run of words may sit in (its
    record's fields and the quotes of its served edges), as `find_decisions` judges them;
    a key no served row holds is in no answer. One row read, one edge read, then per
    namespace one record read."""
    rows = await _rows(org, keys)
    if not rows:
        return {}
    edges = await store.edges_of_decisions(org, sorted(rows))
    by_ns: dict[str, list[MemoryKey]] = defaultdict(list)
    for k in rows:
        by_ns[k[0]].append(k)
    out: dict[MemoryKey, list[str]] = {}
    for ns, found in sorted(by_ns.items()):
        active = await records.active_decision_records(org, ns, sorted({k[4] for k in found}))
        record_of = {(r.memory_key, *r.identity): parse_record_json(r.record_json) for r in active}
        for k in found:
            served_edges = [e for e in edges.get(k, ()) if e.state in _SERVED_EDGES]
            out[k] = _texts(record_of.get((k[4], k[1], k[2], k[3]), {}), served_edges)
    return out


async def citing_counts(
    org: str, doc_namespace: str, uris: Sequence[str], *, excluding: Collection[str]
) -> dict[str, int]:
    """address -> the served edges citing it whose decision is not in `excluding` (memory
    ids): the other decisions a retitle marks "source changed". One edge read."""
    if not uris:
        return {}
    counts: dict[str, int] = defaultdict(int)
    for e in await store.edges_of_documents(org, doc_namespace, sorted(set(uris))):
        if e.state in _SERVED_EDGES and e.memory_id not in excluding:
            counts[e.source_uri] += 1
    return dict(counts)


async def cited_documents(org: str, keys: Sequence[MemoryKey]) -> dict[MemoryKey, str]:
    """key -> the address of the meeting or thread each decision cites in its own
    namespace, read from its edges in any state (a removed document's edge still names
    it), a served edge first, then the newest; a decision citing none is in no answer."""
    out: dict[MemoryKey, str] = {}
    for key, edges in (await store.edges_of_decisions(org, keys)).items():
        own = [e for e in edges if e.doc_namespace == key[0] and e.origin in DISCUSSION_ORIGINS]
        if own:
            best = max(own, key=lambda e: (e.state in _SERVED_EDGES, e.changed_at or _EPOCH))
            out[key] = best.source_uri
    return out


async def served_outcomes(
    org: str, keys: Collection[MemoryKey]
) -> dict[MemoryKey, tuple[str, str]]:
    """key -> (memory id, the outcome a listing shows) of each served decision of `keys`."""
    return {
        k: (row.memory_id, _value_text(row)[:OUTCOME_CHARS])
        for k, row in (await _rows(org, keys)).items()
    }


def _value_text(row: MemoryRow) -> str:
    value = row.value
    if isinstance(value, dict):
        return str(value.get("outcome") or "")
    return value if isinstance(value, str) else ""


__all__ = [
    "OUTCOME_CHARS",
    "FoundDecision",
    "cited_documents",
    "citing_counts",
    "find_decisions",
    "texts_of",
]


# ---- What a speaker erasure does to the decisions it found ----

PURGE_BATCH = 500  # not a setting: keys one purge_decisions call takes
# How long one purge waits on its own mutations before it answers the keys left. A key
# with history or entity rows takes two or three purge calls: the history and entity
# mutations are sent unwaited, and the history only once the entity rows are gone.
PURGE_SETTLE_S: Final = 30.0  # not a setting: the caller's next call purges the rest
PURGE_POLL_S: Final = 0.5  # not a setting: the wait between two reads of the mutations


async def purge(org: str, keys: Sequence[MemoryKey], *, erasure_id: str) -> list[MemoryKey]:
    """Every version and copy of these decisions, frozen ones included, in batches; the
    vectors are rebuilt at the next hourly audit. `purge_decisions` takes its own fence,
    so the caller holds none. Keys a call leaves unconfirmed (a mutation still running, a
    busy fence, a content send that may land) are purged again once the decision tables
    run no mutation, for up to `PURGE_SETTLE_S`. Idempotent. Answers the keys still
    unconfirmed: their heads are gone, so no read finds them again, and the caller keeps
    them for its next call."""
    left = sorted(set(keys))
    deadline = time.monotonic() + PURGE_SETTLE_S
    while left:
        done = 0
        for i in range(0, len(left), PURGE_BATCH):
            done += await decision_purge.purge_decisions(
                org,
                left[i : i + PURGE_BATCH],
                cause="erasure",
                pass_id=erasure_id,
                vectors="now",
            )
        if done >= len(left):
            return []
        left = await _unconfirmed(org, left)
        if not left or not await _settled(deadline):
            break
    return left


async def _unconfirmed(org: str, keys: Sequence[MemoryKey]) -> list[MemoryKey]:
    """The keys with an edge left: a confirmed erasure purge deletes every edge of its key."""
    edges = await store.edges_of_decisions(org, keys)
    return sorted(k for k, found in edges.items() if any(e.state != "deleted" for e in found))


async def _settled(deadline: float) -> bool:
    """Wait until no decision table runs a mutation, a poll at a time; False once
    `deadline` passes first."""
    while (wait := deadline - time.monotonic()) > 0:
        await asyncio.sleep(min(PURGE_POLL_S, wait))
        if not await purge_store.unfinished_mutations():
            return True
    return False


async def residue(org: str, keys: Sequence[MemoryKey]) -> dict[str, int]:
    """What the recorded decision keys still hold, by census key: rows of `loom.memory`
    (every version), `loom.memory_versions` and `loom.decision_reviews`
    (`decisions:<table>`), edges not yet written deleted (`decisions:loom.decision_sources`)
    and, under the Postgres authority, its heads and revisions
    (`decisions:pg:memory_current`, `decisions:pg:memory_journal`). A key with nothing left
    counts nothing."""
    wanted = sorted(set(keys))
    by_ns: dict[str, list[str]] = defaultdict(list)
    for k in wanted:
        by_ns[k[0]].append(k[4])
    out: dict[str, int] = defaultdict(int)
    for ns, names in sorted(by_ns.items()):
        for start in range(0, len(names), PURGE_BATCH):
            for table, n in (
                await purge_store.rows_left(org, ns, names[start : start + PURGE_BATCH])
            ).items():
                out[f"decisions:{table}"] += n
    edges = await store.edges_of_decisions(org, wanted)
    out["decisions:loom.decision_sources"] += sum(
        1 for found in edges.values() for e in found if e.state in _SERVED_EDGES
    )
    if pg.enabled():
        for start in range(0, len(wanted), PURGE_BATCH):
            identities = [(org, *k) for k in wanted[start : start + PURGE_BATCH]]
            for table, n in (await pg_memory.key_rows_left(identities)).items():
                out[f"decisions:pg:{table}"] += n
    return {t: n for t, n in out.items() if n}


async def edge_clock() -> datetime:
    """The clock an edge's `changed_at` is stamped on (the store's), for a `since` that
    `late_edges` compares with it."""
    return await store.clock()


async def late_edges(
    org: str, doc_namespace: str, revisions: Mapping[str, int], since: datetime
) -> list[MemoryKey]:
    """The decisions mined, after `since`, from a document of `revisions` (address -> the
    revision the erasure rewrote) at or below that revision: an extraction that read the
    text before the rewrite. Whatever they quote, they go."""
    if not revisions:
        return []
    out: set[MemoryKey] = set()
    for e in await store.edges_of_documents(org, doc_namespace, sorted(revisions)):
        if e.state not in _SERVED_EDGES or e.changed_at is None:
            continue
        if e.doc_revision <= revisions[e.source_uri] and e.changed_at > since:
            out.add(e.key)
    return sorted(out)


# ---- What a person erasure does to the decisions it keeps ----

RECORD_PAGE: Final = 500  # not a setting: records one people-field read holds
_FIRST_RECORD: Final = "00000000-0000-0000-0000-000000000000"
SCRUB_REASON: Final = "person erasure"


def purgeable(key: MemoryKey) -> bool:
    """Whether a decision is the extractor's, the one writer whose decisions an erasure
    purges with every version and copy; another writer's is kept and changed."""
    return key[1:4] == (EXTRACTOR_AGENT, "-", "-")


async def holding_pages(
    org: str, namespace: str, person_keys: Collection[str], *, limit: int
) -> AsyncIterator[list[MemoryKey]]:
    """The decision keys of `namespace` a stored record of which, of any status, writer
    or version, holds one of `person_keys` as its owner or decision maker, a page of
    `limit` at a time in key order: no count of them stops the read."""
    after = ""
    while page := await purge_store.keys_holding(
        org, namespace, sorted(person_keys), after=after, limit=limit
    ):
        yield page
        if len(page) < limit:
            return
        after = page[-1][4]


async def decision_namespaces(org: str, where: str, params: Mapping[str, object]) -> list[str]:
    """The namespaces holding a decision record under an org-wide view's fragment."""
    return await records.decision_namespaces(org, where, dict(params))


QuotedOf = Callable[[list[tuple[MemoryKey, str]]], Awaitable[set[tuple[MemoryKey, str]]]]


async def judge_keys(
    org: str,
    namespace: str,
    keys: Collection[MemoryKey],
    quoted_of: QuotedOf,
    *,
    person_keys: Collection[str],
    needles: Needles,
) -> dict[MemoryKey, Judged]:
    """Each decision of `keys` in `namespace` judged over every version and pending
    proposal it holds and over its stored records (`held`); `quoted_of` answers which of
    the (key, record or proposal id) pairs asked some page found quoting the person. One
    version read and one people read."""
    names = sorted({k[4] for k in keys})
    with decision_reads():
        read = await decision_versions_read.versions(org, namespace, names, with_proposals=True)
        held = await purge_store.holding_of(org, namespace, sorted(person_keys), names)
    quoted = await quoted_of([(k, v.version_id) for k in keys for v in read.get(k[4], [])])
    return {
        k: judged_versions(
            read.get(k[4], []),
            {i for kk, i in quoted if kk == k},
            held=k[4] in held,
            person_keys=person_keys,
            needles=needles,
        )
        for k in keys
    }


def kept_record(
    record: Mapping[str, object], *, scrub: bool, person_keys: Collection[str]
) -> dict[str, object]:
    """A kept decision's record rewritten: with `scrub`, its texts emptied and marked
    scrubbed; always, the person's keys out of its owner and decision maker refs. Its
    names, groups, bases, status and said time stay."""
    out = dict(record)
    if scrub:
        out.update({f: "" for f in SCRUBBED_FIELDS if out.get(f)})
        out["scrubbed"] = True
    gone = set(person_keys)
    for name in REF_FIELDS:
        raw = out.get(name)
        if not isinstance(raw, str) or not raw:
            continue
        try:
            ref = json.loads(raw)
        except ValueError:
            continue
        if isinstance(ref, dict) and isinstance(ref.get("keys"), list):
            ref["keys"] = [k for k in ref["keys"] if k not in gone]
            out[name] = json.dumps(ref, separators=(",", ":"), sort_keys=True)
    return out


async def restamp_kept(
    org: str, key: MemoryKey, scrubbed: Collection[str], *, person_keys: Collection[str]
) -> int:
    """A kept decision's records rewritten in place, each once, built from storage: every
    record of `key` whose id is in `scrubbed` (its texts emptied, marked scrubbed) or one
    stored row of which holds one of the person's keys, those keys removed from its refs.
    One call of the key's in-place rewrite (`records.restamp_records`) in its erasure form,
    which also deletes each record's lower versions, its field rows and the conflict rows
    naming it, all of which may hold the texts or the keys; each change carries the version
    read, and keeps its stored status and validity. Answers the records left (moved since
    the read): the caller runs it again."""
    ns, memory_key = key[0], key[4]
    changes: dict[str, record_writes.RecordChange] = {}
    after = _FIRST_RECORD
    while True:
        page: list[HeldRecord] = await purge_store.records_holding(
            org, ns, memory_key, sorted(person_keys), scrubbed, after=after, limit=RECORD_PAGE
        )
        for r in page:
            changes[r.record_id] = record_writes.RecordChange(
                kept_record(
                    parse_record_json(r.record_json),
                    scrub=r.record_id in scrubbed,
                    person_keys=person_keys,
                ),
                read_version=r.version,
            )
        if len(page) < RECORD_PAGE:
            break
        after = page[-1].record_id
    if not changes:
        return 0
    landed = await record_writes.restamp_records(
        org, ns, SCHEMA_NAME, memory_key, changes, scrub=True
    )
    return len(changes) - landed


async def scrub_versions(
    org: str, key: MemoryKey, scrub: Mapping[str, Sequence[int]], *, redacted_by: str
) -> None:
    """Each scrubbed version's other places: its quotes, and the speaker of an edge that
    supports no other version, emptied on the key's edges under the erasure cause, which
    no later extraction replaces; and each memory version holding its text redacted as
    `memory.redact` leaves a version, its typed records kept (`restamp_kept` rewrote them).
    The live head is never one of them. Idempotent."""
    if not scrub:
        return
    active = await records.active_decision_records(org, key[0], [key[4]])
    active_id = next((r.record_id for r in active if r.identity == key[1:4]), None)
    await store.stamp_versions(org, key, sorted(scrub), active_id=active_id, cause=ERASURE_CAUSE)
    versions = sorted({v for held in scrub.values() for v in held})
    for version, memory_id in sorted((await purge_store.version_ids(org, key, versions)).items()):
        target = await find_history_target(org, memory_id, version)
        if target is None or target.redacted_at is not None:
            continue
        out = await curation.redact_version(
            org,
            target,
            version,
            memory_id=memory_id,
            reason=SCRUB_REASON,
            redacted_by=redacted_by,
            gated=False,
            keep_records=True,
        )
        if out.refused_head:
            log.info("person erasure: the live head of a kept decision is not redacted")


async def delete_proposals(org: str, key: MemoryKey, proposal_ids: Sequence[str]) -> None:
    """A kept decision's pending proposals that quote or link the person, deleted."""
    await purge_store.delete_proposals(org, key, proposal_ids)


async def clear_people(org: str, key: MemoryKey, person_keys: Collection[str]) -> int:
    """The person's people tags out of every live row of the decision's key: one memory
    version over each head with the head's content and said time, so no decision version
    is added. Under the Postgres authority a head written since its read answers a
    contention, and the heads are read and written again. Answers the rows written."""
    tags = set(person_tags(person_keys))
    idents = await purge_store.tagged_heads(org, key[0], [key[4]], sorted(person_keys))
    if not idents:
        return 0
    version = next_version()
    for _ in range(settings.pg_admission_rounds):
        heads = await memory_rows_by_identity_keys(idents, sequential=True)
        rows, read = [], []
        for ident in idents:
            head = heads.get(ident)
            if head is None or tags.isdisjoint(head.tags or ()):
                continue
            kept = [t for t in head.tags or () if t not in tags]
            rows.append(
                build_memory_version_row(head, version=version_over(head, version), tags=kept)
            )
            read.append(head)
        try:
            await insert_versions_over_heads(rows, read)
            return len(rows)
        except AdmissionContendedError:
            continue
    raise AdmissionContendedError("a kept decision's heads kept changing")


async def kept_residue(
    org: str,
    key: MemoryKey,
    scrub: Mapping[str, Sequence[int]],
    proposals: Sequence[str],
    *,
    clear: bool,
    person_keys: Collection[str],
) -> dict[str, int]:
    """What a kept decision still holds, by census key: its scrubbed versions' texts and
    deleted proposals (`decision_scrub:<table>`) and, when its people fields were
    cleared, the rows still holding one of the person's keys (`decision_people:<table>`)."""
    out: dict[str, int] = {}
    versions = sorted({v for held in scrub.values() for v in held})
    for table, n in (
        await purge_store.scrub_left(org, key, sorted(scrub), versions, proposals)
    ).items():
        out[f"decision_scrub:{table}"] = n
    if clear:
        for table, n in (
            await purge_store.people_left(org, key[0], [key[4]], sorted(person_keys))
        ).items():
            out[f"decision_people:{table}"] = n
    return out
