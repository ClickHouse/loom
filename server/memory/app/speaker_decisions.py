"""The decisions mined from meetings and chats that quote or name one person: what a
person preview lists and a person erasure judges, version by version
(`server.memory.domain.decision_verdicts`; docs/architecture/speaker-erasure.md,
"Decisions version by version"), and what the erasure writes to the decisions it purges
or keeps. A quote is the person's turn in the map of the revision its edge cites (the
head's, or a version below the head a person erasure reads). Decisions copied into other
namespaces are found too: the caller decides which it may list.
"""

from __future__ import annotations

import asyncio
import time
from collections import defaultdict
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Final

from server.core import pg
from server.core.ch import decision_reads
from server.core.datetimes import UNIX_EPOCH, as_aware_utc
from server.core.naming import key_names
from server.erasure.domain.person_hash import Needles
from server.erasure.domain.speaker_match import names_person, quoted_runs
from server.knowledge.domain.discussion import normalize_name
from server.knowledge.domain.speaker_text import SPEAKER_ERASURE_ACTOR
from server.memory.app import decision_purge, decision_versions_read
from server.memory.app import records as record_writes
from server.memory.app.decision import read_class
from server.memory.app.decision_lineage import frozen_by, served
from server.memory.app.decision_review import review_lease
from server.memory.app.decision_trust import _value_withheld
from server.memory.app.decisions import parse_record_json
from server.memory.domain.decision_people import key_tags
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.decision_statement import alternatives
from server.memory.domain.decision_verdicts import (
    Cited,
    Judged,
    Kept,
    PersonWords,
    judged_versions,
    kept_record,
    quoted_ids,
    quotes,
    version_texts,
)
from server.memory.domain.decision_versions import VersionRead
from server.memory.domain.labels import left_by_a_move
from server.memory.domain.lineage import (
    DISCUSSION_ORIGINS,
    ERASURE_CAUSE,
    LineageEdge,
    MemoryKey,
    own_edges,
    restore_edge,
    written_by_a_person,
)
from server.memory.domain.provenance import pipeline_actor, strictest_of
from server.memory.domain.redaction_lineage import ERASURE_SCRUB_REASON
from server.memory.domain.trust import row_content_sha256
from server.memory.store import MemoryRow, memory_rows_by_identity_keys, pg_memory, records
from server.memory.store import decision_purge as purge_store
from server.memory.store import decision_sources as store
from server.memory.store.decision_purge import HeldRecord

_SERVED_EDGES = ("live", "kept")
_EPOCH = datetime(1970, 1, 1)
OUTCOME_CHARS = 200  # not a setting: wire contract of a listed outcome


@dataclass(frozen=True, slots=True)
class FoundDecision:
    key: MemoryKey  # (namespace, agent, user_id, session_id, memory_key)
    memory_id: str
    outcome: str  # the first OUTCOME_CHARS characters; '' for a row of sensitivity high
    source_uri: str
    frozen_by: str  # why the row stays when its document leaves, '' when it does not
    quoting: bool  # its current version quotes the person, as far as this page tells
    naming: bool  # its current version does not quote them, and a version names them
    # The copied class its text is read by (`decision.read_class`): its writer's row's and
    # that of the record of its current version, the row's alone with no record version.
    source_class: str = ""
    # The addresses of the judged documents its served edges cite: its own sources there.
    sources: tuple[str, ...] = ()
    # (address, text) of each of its quotes that is the person's turn or names their
    # label, which may hold fewer words than a run: what a record of it keeps of them.
    turn_quotes: tuple[tuple[str, str], ...] = ()
    # The person's runs of words the texts of its versions hold: what a record of it keeps
    # of them beside `turn_quotes`, as no preview may have recorded its sources' runs.
    runs: frozenset[tuple[str, ...]] = frozenset()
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


def _turn_quotes(
    edges: Sequence[LineageEdge],
    person_labels: Mapping[str, frozenset[str]],
    person_turn_ids: Mapping[tuple[str, int], frozenset[int]],
) -> tuple[tuple[str, str], ...]:
    """(address, text) of each quote that is the person's turn in the map of the revision
    its edge cites, or names their label."""
    found: set[tuple[str, str]] = set()
    for e in edges:
        turns = person_turn_ids.get((e.source_uri, e.doc_revision), frozenset())
        labels = person_labels.get(e.source_uri, frozenset())
        found.update(
            (e.source_uri, q.text)
            for q in e.quotes
            if (q.turn_id is not None and q.turn_id in turns)
            or (q.speaker and normalize_name(q.speaker) in labels)
        )
    return tuple(sorted(found))


def by_namespace(keys: Iterable[MemoryKey]) -> dict[str, list[MemoryKey]]:
    """`keys` by their namespace, each namespace's in the order given."""
    out: dict[str, list[MemoryKey]] = defaultdict(list)
    for k in keys:
        out[k[0]].append(k)
    return dict(out)


async def _rows(
    org: str, keys: Collection[MemoryKey], *, apart: bool = False
) -> dict[MemoryKey, MemoryRow]:
    """The served row of each decision of `keys` under the namespace's name. With `apart`
    (an erasure's read, whose purge takes a decision's rows under both names), the served
    row where the decision is stored: under the key's other name
    (`decision_purge.heads_under_other_name`, as the cascade judges it) when a labelled
    write moved the decision into the derived shadow, leaving a move's tombstone under the
    namespace's name or, once the retention window took that, no row. Its edges and
    records stay under the namespace's name either way. Without `apart`, as a read of the
    namespace serves, such a decision is left out."""
    idents = [(org, *k) for k in keys]
    found = await memory_rows_by_identity_keys(idents, include_tombstoned=apart)
    moved = [i for i in idents if apart and ((row := found.get(i)) is None or left_by_a_move(row))]
    if moved:
        found = {**found, **await decision_purge.heads_under_other_name(moved)}
    return {k6[1:]: row for k6, row in found.items() if served(row)}


async def _by_namespace(
    org: str, keys: Iterable[MemoryKey]
) -> AsyncIterator[tuple[list[MemoryKey], list[tuple[MemoryKey, records.DecisionRecord]]]]:
    """Per namespace of `keys`, in order: its keys, sorted, and each active record under
    them with the decision key of its writer, as the read answers them. One record read
    a namespace."""
    for ns, found in sorted(by_namespace(keys).items()):
        active = await records.active_decision_records(org, ns, sorted({k[4] for k in found}))
        yield sorted(found), [((ns, *r.identity, r.memory_key), r) for r in active]


def _stored_class(classes: Iterable[str]) -> str:
    """The class `read_class` takes for a writer's active records at one key: the
    strictest of those that store one (`provenance.strictest_of`), '' when none does. A
    writer holds two after two writes that raced."""
    stated = [c for c in classes if c]
    return strictest_of(*stated) if stated else ""


async def find_decisions(
    org: str,
    doc_namespace: str,
    runs: Mapping[str, set[tuple[str, ...]]],
    *,
    person_labels: Mapping[str, frozenset[str]],
    person_turn_ids: Mapping[tuple[str, int], frozenset[int]],
    needles: Needles,
    person_keys: Collection[str] = (),
    edges: Sequence[LineageEdge] | None = None,
    apart: bool = False,
) -> list[FoundDecision]:
    """The served decisions mined from the documents of `runs` (address -> the person's
    runs of words in it) that this page finds quoting the person in a version or a
    proposal, or that name them in one, each with the ids quoting here (`quoted`): a caller
    judges a decision once over every page's ids (`judge_keys`). `person_turn_ids`:
    (address, revision) -> the person's turns in the map of that revision. `edges`: what
    `served_edges` answered for documents that include those of `runs`, when the caller
    read them already. `apart`: an erasure's read, which also finds a decision a labelled
    write stored in the derived shadow by its row there (`_rows`); a preview's lists none.
    One edge read unless given, one row read (two for a decision stored apart), then per
    namespace of the decisions one version read and one author read. Each found decision
    names the class its text is read by (`decision.read_class`), from its row and the
    record of its current version, which the version read holds."""
    if edges is None:
        edges = await served_edges(org, doc_namespace, list(runs))
    words = PersonWords(doc_namespace, runs, person_labels, person_turn_ids, frozenset(person_keys))
    by_key: dict[MemoryKey, list[LineageEdge]] = defaultdict(list)
    for e in edges:
        if e.source_uri in runs:
            by_key[e.key].append(e)
    if not by_key:
        return []
    rows = await _rows(org, by_key, apart=apart)
    found: list[FoundDecision] = []
    for ns, keys in sorted(by_namespace(rows).items()):
        read = await decision_versions_read.versions(
            org, ns, sorted({k[4] for k in keys}), with_proposals=True
        )
        authors = await store.content_authors(
            org, ns, [(rows[k].memory_key, row_content_sha256(rows[k])) for k in keys]
        )
        for k in sorted(keys):
            found.extend(
                _judged(k, rows[k], by_key[k], authors.get(k[4]), read.get(k, []), words, needles)
            )
    return found


def _judged(
    key: MemoryKey,
    row: MemoryRow,
    edges: Sequence[LineageEdge],
    author: str | None,
    versions: Sequence[VersionRead],
    words: PersonWords,
    needles: Needles,
) -> list[FoundDecision]:
    current = next((v for v in versions if v.current), None)
    if versions:
        texts = [t for v in versions for t in version_texts(v)]
        quoted = quoted_ids(versions, edges, words)
        judgement = judged_versions(
            versions, quoted, held=False, person_keys=words.person_keys, needles=needles
        ).judgement
    else:
        # No record version (its writer holds no active record): every edge, as one version.
        texts = _texts({}, edges)
        cited = [
            Cited(e.doc_namespace, e.source_uri, e.doc_revision, e.speaker_keys, e.quotes)
            for e in edges
        ]
        quoted = frozenset()
        hit = quotes(texts, cited, words)
        judgement = "quoting" if hit else "naming" if names_person(texts, needles) else ""
    if not judgement:
        return []
    edge = next((e for e in edges if e.state == "kept"), edges[0])
    outcome_text = (current.texts.get("outcome") if current else "") or _value_text(row)
    person_runs = set().union(*(words.runs.get(e.source_uri, ()) for e in edges))
    return [
        FoundDecision(
            key=key,
            memory_id=row.memory_id,
            outcome=_listed_outcome(row, outcome_text),
            source_uri=edge.source_uri,
            frozen_by=frozen_by(
                row, restore_edge(own_edges(str(row.memory_id), edges)), content_author=author
            ),
            quoting=judgement == "quoting",
            naming=judgement == "naming",
            source_class=read_class(current.source_class if current else "", row),
            sources=tuple(sorted({e.source_uri for e in edges})),
            turn_quotes=_turn_quotes(edges, words.labels, words.turn_ids),
            runs=quoted_runs(texts, person_runs),
            quoted=quoted,
            versioned=bool(versions),
        )
    ]


async def stored_rows(org: str, keys: Collection[MemoryKey]) -> dict[MemoryKey, MemoryRow]:
    """The served row of each decision of `keys` where it is stored (`_rows` with
    `apart`): an erasure reads a decision's texts from it (`every_text_of`) and records a
    decision it leaves under its name and label set. One row read, two for a decision
    stored apart."""
    return await _rows(org, keys, apart=True)


async def texts_of(
    org: str, keys: Collection[MemoryKey], *, apart: bool = False
) -> dict[MemoryKey, list[str]]:
    """key -> every text of each served decision of `keys` a run of words may sit in (its
    record's fields and the quotes of its served edges), as `find_decisions` judges one
    with no record version; a key no served row holds is in no answer. `apart`: an
    erasure's read, which takes a decision's row where it is stored (`_rows`). One row
    read, one edge read, then per namespace one record read."""
    return await _row_texts(org, await _rows(org, keys, apart=apart))


async def _row_texts(org: str, rows: Mapping[MemoryKey, MemoryRow]) -> dict[MemoryKey, list[str]]:
    """`texts_of` over the served rows of decisions already read: their edges and records
    stay under the namespace's name wherever the row is stored."""
    if not rows:
        return {}
    edges = await store.edges_of_decisions(org, sorted(rows))
    out: dict[MemoryKey, list[str]] = {}
    async for found, active in _by_namespace(org, rows):
        record_of = {k: parse_record_json(r.record_json) for k, r in active}
        for k in found:
            serving = [e for e in edges.get(k, ()) if e.state in _SERVED_EDGES]
            out[k] = _texts(record_of.get(k, {}), serving)
    return out


async def every_text_of(
    org: str, rows: Mapping[MemoryKey, MemoryRow]
) -> dict[MemoryKey, list[str]]:
    """key -> every text of each decision of `rows` (its served row, as `stored_rows`
    reads it) a run of words may sit in, over every version and proposal it holds
    (`version_texts`), as a person erasure judges it; one with no record version as
    `texts_of` answers it. Per namespace one version read, then for those with none one
    edge read and per namespace one record read."""
    out: dict[MemoryKey, list[str]] = {}
    whole: list[MemoryKey] = []
    for ns, found in sorted(by_namespace(rows).items()):
        read = await decision_versions_read.versions(
            org, ns, sorted({k[4] for k in found}), with_proposals=True
        )
        for k in found:
            if versions := read.get(k):
                out[k] = [t for v in versions for t in version_texts(v)]
            else:
                whole.append(k)
    return out | await _row_texts(org, {k: rows[k] for k in whole})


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


async def served_edges(org: str, doc_namespace: str, uris: Sequence[str]) -> list[LineageEdge]:
    """The served edges citing `uris` of `doc_namespace`. One edge read."""
    if not uris:
        return []
    edges = await store.edges_of_documents(org, doc_namespace, sorted(set(uris)))
    return [e for e in edges if e.state in _SERVED_EDGES]


def cited_revisions(edges: Sequence[LineageEdge]) -> dict[str, set[int]]:
    """address -> the revisions of it `edges` name, a revision not known (0) left out: the
    maps a speaker erasure judges the decisions mined from a version below a head by."""
    out: dict[str, set[int]] = defaultdict(set)
    for e in edges:
        if e.doc_revision > 0:
            out[e.source_uri].add(e.doc_revision)
    return dict(out)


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
) -> dict[MemoryKey, tuple[str, str, str]]:
    """key -> (memory id, the outcome a listing shows, the class its text is read by) of
    each served decision of `keys`: the row's text, none for a row of sensitivity `high`
    (`_listed_outcome`), under `decision.read_class` of the row and its writer's active
    record, the strictest class where that writer holds two. One row read, then one
    record read a namespace."""
    rows = await _rows(org, keys)
    stored: dict[MemoryKey, list[str]] = defaultdict(list)
    async for _found, active in _by_namespace(org, rows):
        for k, r in active:
            stored[k].append(r.source_class)
    return {
        k: (
            row.memory_id,
            _listed_outcome(row, _value_text(row)),
            read_class(_stored_class(stored.get(k, ())), row),
        )
        for k, row in rows.items()
    }


async def served_keys(org: str, keys: Collection[MemoryKey]) -> set[MemoryKey]:
    """The decisions of `keys` a read serves a row of: those a preview can list
    (`served_outcomes`). One row read, a decision statement: a row it misses keeps its
    decision."""
    with decision_reads():
        return set(await _rows(org, keys))


def _value_text(row: MemoryRow) -> str:
    value = row.value
    if isinstance(value, dict):
        return str(value.get("outcome") or "")
    return value if isinstance(value, str) else ""


def _listed_outcome(row: MemoryRow, text: str) -> str:
    """The outcome a listing shows of a decision whose row is `row`: the first
    OUTCOME_CHARS characters of `text`, and none of a row a read that writes no audit
    row serves without its value (`decision_trust._value_withheld`): a listing is no
    audited read of the row."""
    return "" if _value_withheld(row) else text[:OUTCOME_CHARS]


__all__ = [
    "OUTCOME_CHARS",
    "FoundDecision",
    "cited_documents",
    "cited_revisions",
    "citing_counts",
    "every_text_of",
    "find_decisions",
    "served_edges",
    "stored_rows",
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
    them for its next call. The lineage link erase and the holders' sets the purge sends
    are the speaker erasure's (`SPEAKER_ERASURE_ACTOR`)."""
    left, _moved = await purge_over(org, keys, erasure_id=erasure_id)
    return left


async def purge_over(
    org: str,
    keys: Sequence[MemoryKey],
    *,
    erasure_id: str,
    held_at: Mapping[str, int] | None = None,
    held_there: Mapping[str, int] | None = None,
    since: int | None = None,
) -> tuple[list[MemoryKey], list[MemoryKey]]:
    """`purge` over the head versions its caller judged, under the namespace's name and
    its other name, of keys of one namespace (`purge_decisions`): HeadsMoved names a key
    written under either name before the namespace's group deletes anything. A key whose
    head under the other name moves after that group's deletes keeps its rows there and
    is left unconfirmed (`_purge_other_name`); one read of the heads there of the keys
    left, before each wait, leaves such a key out of the calls after it, and so does,
    with `since`, a record written at a key left with no row above it
    (`recorded_since`), which moves no head. Answers the keys still unconfirmed and
    those left out."""
    left = sorted(set(keys))
    moved: list[MemoryKey] = []
    deadline = time.monotonic() + PURGE_SETTLE_S
    while left:
        done = 0
        for i in range(0, len(left), PURGE_BATCH):
            with pipeline_actor(SPEAKER_ERASURE_ACTOR):
                done += await decision_purge.purge_decisions(
                    org,
                    left[i : i + PURGE_BATCH],
                    cause="erasure",
                    pass_id=erasure_id,
                    vectors="now",
                    saga=erasure_id,
                    held_at=held_at,
                    held_there=held_there,
                )
        if done >= len(left):
            return [], moved
        left = await _unconfirmed(org, left)
        if held_there is not None and left:
            there = await _written_there(org, left, held_there)
            moved += there
            left = [k for k in left if k not in there]
        if since is not None and left:
            recorded = await recorded_since(org, left, since)
            moved += sorted(recorded)
            left = [k for k in left if k not in recorded]
        if not left or not await _settled(deadline):
            break
    return left, moved


async def _written_there(
    org: str, keys: Sequence[MemoryKey], held_there: Mapping[str, int]
) -> list[MemoryKey]:
    """The keys whose newest row under the other name stands at another version than
    `held_there` names, or stands where it names none: a write since the caller's read. A
    key with no row there passes, its rows going already. One row read."""
    rows = await decision_purge.rows_under_other_name([(org, *k) for k in keys])
    return [
        k
        for k in keys
        if (row := rows.get((org, *k))) is not None and int(row.version) != held_there.get(k[4])
    ]


@dataclass(frozen=True, slots=True)
class Head:
    """A key's newest row under one name as a judgement read it: its version, who wrote
    it, and the hash of what it states ('' where unread)."""

    version: int
    actor: str
    content_sha256: str = ""


# A key's heads under the namespace's name and under its other name, None where it had
# none.
Heads = tuple[Head | None, Head | None]
# Their versions, which a purge over them checks (`purge_held`).
HeldAt = tuple[int | None, int | None]


async def head_rows(org: str, keys: Sequence[MemoryKey]) -> dict[MemoryKey, Heads]:
    """key -> its newest row under the namespace's name and under its other name, read
    from the memory authority, tombstones and a move's tombstone included: what a purge
    over the heads a judgement read checks (`held_at`), who wrote each, and what it
    states. Two row reads, decision statements."""
    idents = [(org, *k) for k in keys]
    with decision_reads():
        here = await memory_rows_by_identity_keys(idents, sequential=True, include_tombstoned=True)
    there = await decision_purge.rows_under_other_name(idents)

    def head(row: MemoryRow | None) -> Head | None:
        return None if row is None else Head(int(row.version), row.actor, row_content_sha256(row))

    return {k: (head(here.get(i)), head(there.get(i))) for k, i in zip(keys, idents, strict=True)}


def held_at(heads: Heads) -> HeldAt:
    """The versions of `heads`."""
    return (
        None if heads[0] is None else heads[0].version,
        None if heads[1] is None else heads[1].version,
    )


def headed_by_a_person(heads: Heads, since: int, *, here: bool = False) -> bool:
    """Whether the key's head under its other name (the derived shadow), or with `here`
    its head under either name, stands above `since` and a person wrote it
    (`written_by_a_person`). Read from the memory authority, it holds a person's write
    that ClickHouse's history may not hold yet."""
    return any(
        h is not None and h.version > since and written_by_a_person(h.actor)
        for h in (heads if here else heads[1:])
    )


async def written_since(
    org: str, keys: Collection[MemoryKey], since: int, *, here: bool = False
) -> set[MemoryKey]:
    """The extractor's decisions of `keys` whose history in the derived shadow (with
    `here`, under the namespace's name) holds a version a person wrote above `since`
    (`store.written_by_people`): one an erasure's later judgement keeps as theirs, with
    those `headed_by_a_person` says. One history read a namespace, decision statements."""
    out: set[MemoryKey] = set()
    for namespace, page in sorted(by_namespace(set(keys)).items()):
        mine = [k for k in page if purgeable(k)]
        found = await store.written_by_people(
            org, namespace, [k[4] for k in mine], since=since, own_name=here
        )
        out |= {k for k in mine if k[4] in found}
    return out


async def recorded_since(
    org: str,
    keys: Collection[MemoryKey],
    since: int,
    heads: Mapping[MemoryKey, Heads] | None = None,
) -> set[MemoryKey]:
    """The extractor's decisions of `keys` with a record version written above `since`
    that neither a memory version, nor the key's head in `heads` (`head_rows`; none for a
    key it leaves out), nor mining stated (`recorded_after`): a record written at the key
    with no row, as `memory.record.write` writes one on any writer's token, at the
    extractor's identity too, which moves neither a head nor the history `written_since`
    reads. An erasure's later judgement keeps such a decision as a person's. JUDGE_PAGE
    keys of a namespace a version read with its edges: decision statements."""
    out: set[MemoryKey] = set()
    for namespace, page in sorted(by_namespace(set(keys)).items()):
        mine = sorted(k for k in page if purgeable(k))
        for start in range(0, len(mine), JUDGE_PAGE):
            part = mine[start : start + JUDGE_PAGE]
            with decision_reads():
                read = await decision_versions_read.versions(
                    org, namespace, sorted({k[4] for k in part}), every_name=True
                )
            out |= {
                k
                for k in part
                if recorded_after(read.get(k, []), since, (heads or {}).get(k, (None, None)))
            }
    return out


async def moved_back(org: str, keys: Collection[MemoryKey], since: int) -> set[MemoryKey]:
    """The decisions of `keys`, served under the namespace's name, whose newest row under
    the other name is a move's tombstone above `since` (`left_by_a_move`): a label's
    removal moved them back out of the derived shadow since then, so an erasure requested
    at `since` on a build whose finder read the namespace's name alone may have missed
    them while they were stored there. One row read, a decision statement."""
    idents = [(org, *k) for k in keys]
    there = await decision_purge.rows_under_other_name(idents)
    return {
        k
        for k, i in zip(keys, idents, strict=True)
        if (row := there.get(i)) is not None and left_by_a_move(row) and int(row.version) > since
    }


async def purge_held(
    org: str,
    keys: Sequence[MemoryKey],
    held: Mapping[MemoryKey, HeldAt],
    *,
    erasure_id: str,
    since: int | None = None,
) -> tuple[list[MemoryKey], list[MemoryKey]]:
    """`purge_over` the heads a judgement read (`held`, the `held_at` of its `head_rows`),
    a namespace at a time, `since` passed on: a key whose head under either name stands
    at another version, or stands where the judgement read none, was written since and is
    left out, and the rest purged again without it. Answers the keys still unconfirmed
    and those left out."""
    left: list[MemoryKey] = []
    moved: list[MemoryKey] = []
    for _ns, page in sorted(by_namespace(set(keys)).items()):
        todo = sorted(page)
        while todo:
            at = {k[4]: v for k in todo if (v := held[k][0]) is not None}
            there = {k[4]: v for k in todo if (v := held[k][1]) is not None}
            try:
                waits, written = await purge_over(
                    org, todo, erasure_id=erasure_id, held_at=at, held_there=there, since=since
                )
            except decision_purge.HeadsMoved as e:
                heads_moved = [k for k in todo if k[4] in e.keys]
                moved += heads_moved
                todo = [k for k in todo if k not in heads_moved]
                continue
            left += waits
            moved += written
            break
    return left, moved


async def keep_whole(
    org: str,
    key: MemoryKey,
    quoted: Callable[[str], bool],
    bound: int,
    *,
    person_keys: Collection[str],
    redacted_by: str,
) -> int:
    """A decision a person wrote since an erasure completed (`bound`, the writer's
    clock), none of whose record versions stood by then (`reaches`), kept as the erasure
    keeps one it judges version by version with that bound: under the review leases of
    every writer's row at its memory key (`rewrite_lease`), the quotes of its edges that
    hold the person's words (`quoted`) emptied under the erasure cause, with the speaker
    of an edge left with no quote or naming one of `person_keys`; those keys out of every
    record of the key holding them (`restamp_kept`); its memory versions at or below
    `bound`, under both names, redacted as `scrub_versions` redacts one; then the
    person's people tags out of its rows (`decision_purge.clear_people`). A version above
    the bound, the person's among them, stays as written. Idempotent. Answers what it
    left (an edge or a record rewritten since its read, a version refused as the row's
    live head), which the caller runs it again for."""
    namespace, agent, user_id, session_id, memory_key = key
    async with rewrite_lease(org, key):
        left = await store.stamp_quotes(
            org, key, quoted, person_keys=person_keys, cause=ERASURE_CAUSE
        )
        left += await restamp_kept(org, key, (), person_keys=person_keys)
        writer = (agent, user_id, session_id, memory_key)
        with decision_reads():
            held = await records.writer_versions(org, namespace, [writer], every_name=True)
        versions = {v.version for v in held.get(writer, []) if v.version <= bound}
        left += await decision_purge.redact_decision_versions(
            org, key, versions, reason=ERASURE_SCRUB_REASON, redacted_by=redacted_by
        )
        await decision_purge.clear_people(org, key, person_keys)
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
    (`decisions:pg:memory_current`, `decisions:pg:memory_journal`). The rows and heads
    count under both names of each key's namespace (`naming.key_names`): a labelled write
    stored a decision in the derived shadow, where its purge takes them too. A key with
    nothing left counts nothing."""
    wanted = sorted(set(keys))
    by_ns: dict[str, list[str]] = defaultdict(list)
    for k in wanted:
        by_ns[k[0]].append(k[4])
    out: dict[str, int] = defaultdict(int)
    for ns, names in sorted(by_ns.items()):
        for start in range(0, len(names), PURGE_BATCH):
            for name in key_names(ns):
                for table, n in (
                    await purge_store.rows_left(org, name, names[start : start + PURGE_BATCH])
                ).items():
                    out[f"decisions:{table}"] += n
    edges = await store.edges_of_decisions(org, wanted)
    out["decisions:loom.decision_sources"] += sum(
        1 for found in edges.values() for e in found if e.state in _SERVED_EDGES
    )
    if pg.enabled():
        for start in range(0, len(wanted), PURGE_BATCH):
            identities = [
                (org, name, *k[1:])
                for k in wanted[start : start + PURGE_BATCH]
                for name in key_names(k[0])
            ]
            for table, n in (await pg_memory.key_rows_left(identities)).items():
                out[f"decisions:pg:{table}"] += n
    return {t: n for t, n in out.items() if n}


async def read_back(org: str, doc_namespace: str, uris: Sequence[str]) -> list[MemoryKey]:
    """The decisions read back from the change descriptions `uris` cite (`pr_citation`) in
    `doc_namespace`, in any namespace, while an edge serves them: a person erasure purges
    those of the changes the person authored."""
    if not uris:
        return []
    edges = await store.edges_of_documents(org, doc_namespace, uris)
    return sorted({e.key for e in edges if e.state in _SERVED_EDGES})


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

RECORD_PAGE: Final = 500  # not a setting: records one read of a kept decision holds
HOLDING_PAGE: Final = 500  # not a setting: decision keys one people-field page holds
JUDGE_PAGE: Final = 500  # not a setting: decisions whose versions one judging read holds
_FIRST_RECORD: Final = "00000000-0000-0000-0000-000000000000"


def purgeable(key: MemoryKey) -> bool:
    """Whether a decision is the extractor's, the one writer whose decisions an erasure
    purges with every version and copy; another writer's is kept and changed."""
    return key[1:4] == purge_store.EXTRACTOR


async def holding_pages(
    org: str, namespace: str, person_keys: Collection[str], *, limit: int
) -> AsyncIterator[list[MemoryKey]]:
    """The decisions of `namespace`, one per key and writer with a stored record, of any
    status or version, holding one of `person_keys` as its owner or decision maker, a page
    of `limit` at a time in (key, writer) order: no count of them stops the read."""
    after: MemoryKey | None = None
    while True:
        # Decision statements: a short page keeps the person's keys on a kept decision.
        with decision_reads():
            page = await purge_store.keys_holding(
                org, namespace, sorted(person_keys), after=after, limit=limit
            )
        if not page:
            return
        yield page
        if len(page) < limit:
            return
        after = page[-1]


async def decision_namespaces(org: str) -> list[str]:
    """The namespaces of `org` holding a decision record, but the mirrors and code stores.
    A decision statement: a namespace left out keeps the person's keys on its decisions."""
    with decision_reads():
        return await records.decision_namespaces(org)


# Which (key, record or proposal id) pairs of the versions read quote the person.
QuotedOf = Callable[
    [Mapping[MemoryKey, Sequence[VersionRead]]], Awaitable[Collection[tuple[MemoryKey, str]]]
]


def quoted_in(quoted: Mapping[MemoryKey, Collection[str]]) -> QuotedOf:
    """A `QuotedOf` answering from the ids each decision's pages found quoting."""

    async def quoted_of(
        read: Mapping[MemoryKey, Sequence[VersionRead]],
    ) -> set[tuple[MemoryKey, str]]:
        return {
            (k, v.version_id)
            for k, versions in read.items()
            for v in versions
            if v.version_id in quoted.get(k, ())
        }

    return quoted_of


async def judge_keys(
    org: str,
    keys: Collection[MemoryKey],
    quoted_of: QuotedOf,
    *,
    person_keys: Collection[str],
    needles: Needles,
    apart: bool = False,
    bounded: Mapping[MemoryKey, int] | None = None,
) -> dict[MemoryKey, Judged]:
    """Each decision of `keys`, of any namespace, judged over every version and
    proposal it holds and over its stored records (`held`); `quoted_of` answers which of
    the versions read quote the person. `apart`: an erasure's judgement, whose versions
    name the memory versions under both names of a namespace whatever its caller reads
    (`decision_versions_read.versions` with `every_name`), so its scrub redacts one a
    labelled write stored in the derived shadow; a preview's names those its caller is
    served. `bounded`: each key a person wrote since its bound (an erasure's completion),
    judged by what it held then. One none of whose versions stood by its bound
    (`reaches`: only records written since) is judged as one with no record version,
    `versioned` False, since its versions say nothing of what it held then; another keeps
    only the scrubs of its versions from before the bound (`scrubbed_before`), so a
    version the person wrote since stays as written. JUDGE_PAGE keys of a namespace at a
    time, each page one version read and one people read, of which only the judgements
    are kept."""
    out: dict[MemoryKey, Judged] = {}
    for namespace, of in sorted(by_namespace(set(keys)).items()):
        ordered = sorted(of)
        for start in range(0, len(ordered), JUDGE_PAGE):
            page = ordered[start : start + JUDGE_PAGE]
            out |= await _judged_page(
                org, namespace, page, quoted_of, person_keys, needles, apart, bounded or {}
            )
    return out


async def _judged_page(
    org: str,
    namespace: str,
    page: Sequence[MemoryKey],
    quoted_of: QuotedOf,
    person_keys: Collection[str],
    needles: Needles,
    apart: bool,
    bounded: Mapping[MemoryKey, int],
) -> dict[MemoryKey, Judged]:
    names = sorted({k[4] for k in page})
    with decision_reads():
        read = await decision_versions_read.versions(
            org, namespace, names, with_proposals=True, every_name=apart
        )
        held = await purge_store.holding_of(org, namespace, sorted(person_keys), names)
    # Each writer's decision on its own versions: another writer's at the key are not its.
    versions = {k: read.get(k, []) for k in page}
    for k, bound in bounded.items():
        if k in versions and not reaches(versions[k], bound):
            versions[k] = []
    by_key: dict[MemoryKey, set[str]] = defaultdict(set)
    for k, version_id in await quoted_of(versions):
        by_key[k].add(version_id)
    judged = {
        k: judged_versions(
            versions[k], by_key[k], held=k in held, person_keys=person_keys, needles=needles
        )
        for k in page
    }
    for k, bound in bounded.items():
        if k in judged:
            judged[k] = scrubbed_before(judged[k], versions[k], bound)
    return judged


# The stance of the edge mining writes with a version it places onto a decision, one said
# before the current version included (`decision_lineage_write._add_edge`).
PLACED_STANCE: Final = "changes"


def _written_ns(version: VersionRead) -> int:
    """When `version`'s record was written, in epoch nanoseconds: the unit of a memory
    version, which a write stamps by its clock as the record's write time."""
    return (as_aware_utc(version.ingested_at) - UNIX_EPOCH) // timedelta(microseconds=1) * 1000


def reaches(versions: Sequence[VersionRead], bound: int) -> bool:
    """Whether one of `versions`, a proposal aside, stood by `bound`: one of its memory
    versions is at or below it, or, for one no memory version states (a record written
    with no row, or one whose memory versions a retention window took), its record was
    written by then. A proposal is no version of the decision until a review accepts it."""
    return any(
        not v.proposal
        and (
            any(m <= bound for m in v.memory_versions)
            if v.memory_versions
            else _written_ns(v) <= bound
        )
        for v in versions
    )


def recorded_after(
    versions: Sequence[VersionRead], since: int, heads: Heads = (None, None)
) -> bool:
    """Whether one of `versions`, a proposal aside, was written above `since` with no row
    stating it: a record written at the key with no row since. Not one a memory version
    states, nor one an edge of mining's placement names (`PLACED_STANCE`: a version said
    before the current one is a record with no row, and its document's edge names it),
    nor one whose text one of the key's `heads` holds, whose memory version ClickHouse
    may not hold yet (under the Postgres authority a record reaches ClickHouse before the
    delivery of its row does)."""
    stated = {h.content_sha256 for h in heads if h is not None and h.content_sha256}
    return any(
        not v.proposal
        and not v.memory_versions
        and _written_ns(v) > since
        and not any(e.stance == PLACED_STANCE and v.version_id in e.record_ids for e in v.edges)
        and not v.statement_hashes & stated
        for v in versions
    )


def scrubbed_before(judged: Judged, versions: Sequence[VersionRead], bound: int) -> Judged:
    """`judged` with only the scrubs of its versions from before `bound`: one whose
    scrubbed memory versions are all at or below it, or, for one no memory version
    states, whose record was written by then. A version written since stays as written."""
    unstated = {v.version_id: v for v in versions if not v.memory_versions}
    scrub = {
        rid: ms
        for rid, ms in judged.scrub.items()
        if (_written_ns(unstated[rid]) <= bound if rid in unstated else all(m <= bound for m in ms))
    }
    return replace(judged, scrub=scrub)


@asynccontextmanager
async def rewrite_lease(org: str, key: MemoryKey) -> AsyncIterator[None]:
    """Hold, for the block, the review lease (`decision_review.review_lease`) of every
    writer's row at the decision `key`'s memory key, live or deleted, taken in memory-id
    order: the block rewrites any writer's records at the memory key and untags any
    writer's live row there, and the decision cascade rewrites the key's records under
    the review lease of the extractor's row, so neither it nor another person erasure
    rewrites a record of the memory key while the block does. Two erasure-form rewrites
    of one record that overlap delete each other's copy at its first version
    (`record_rewrites.delete_below`). The writers are every identity that holds a row at
    the memory key or its history in ClickHouse, under the namespace's name or its derived
    shadow's, whose rows the block untags too, and `key`'s own
    (`purge_store.identities_at`); their rows are read from the authority by identity,
    whoever asked for the erasure, as a write reads the heads it decides by. A purged
    key's people clear takes the leases of the rows other writers keep there; a memory key
    with no row takes none. Each lease is waited for as a review waits; one held past the
    wait, or lost, raises OverloadedError."""
    namespace, memory_key = key[0], key[4]
    held = await purge_store.identities_at(org, namespace, [memory_key])
    idents = sorted({(org, *key), *(i for i, h in held.items() if h.memory_id)})
    # A decision statement on ClickHouse, the authority's heads under Postgres: a writer's
    # row it misses is rewritten without its lease.
    with decision_reads():
        rows = await memory_rows_by_identity_keys(idents, sequential=True, include_tombstoned=True)
    async with AsyncExitStack() as stack:
        for memory_id in sorted({str(r.memory_id) for r in rows.values()}):
            await stack.enter_async_context(review_lease(org, memory_id))
        yield


async def restamp_kept(
    org: str, key: MemoryKey, scrubbed: Collection[str], *, person_keys: Collection[str]
) -> int:
    """A kept decision's records rewritten in place, each once, built from storage: each
    record of `key` in `scrubbed` of which a scrub left a row the census counts (its texts
    emptied, marked scrubbed), or one stored row of which holds one of the person's keys,
    those keys removed from its refs.
    The key's in-place rewrite (`records.restamp_records`) in its erasure form, which also
    deletes each record's lower versions and field rows, all of which may hold the texts
    or the keys, but a copy of its new row at the version it was first written at, which
    holds neither: one call for the scrubbed records, which deletes every conflict row
    naming them, as a redaction of their text does, and one for the records whose keys
    alone go, which deletes only their owner and decision maker conflict rows whose side
    of theirs holds one of the keys, the only ones that hold what the rewrite removes: an
    open conflict that never held the person stays. Each change carries the version read,
    and keeps its stored status and validity. Answers the records left (moved since the
    read): the caller runs it again."""
    if not scrubbed and not person_keys:
        return 0
    ns, memory_key = key[0], key[4]
    changes: dict[str, record_writes.RecordChange] = {}
    after = _FIRST_RECORD
    while True:
        # Decision statements: a short page leaves a quote or a person key in place.
        with decision_reads():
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
    scrubs = {rid: c for rid, c in changes.items() if rid in scrubbed}
    clears = {rid: c for rid, c in changes.items() if rid not in scrubbed}
    landed = 0
    if scrubs:
        landed += await record_writes.restamp_records(
            org, ns, SCHEMA_NAME, memory_key, scrubs, scrub=True
        )
    if clears:
        landed += await record_writes.restamp_records(
            org, ns, SCHEMA_NAME, memory_key, clears, scrub=True, conflict_keys=person_keys
        )
    return len(changes) - landed


async def scrub_versions(
    org: str, key: MemoryKey, scrub: Mapping[str, Sequence[int]], *, redacted_by: str
) -> int:
    """Each scrubbed version's other places: its quotes, and the speaker of an edge that
    supports no other version, emptied on the key's edges under the erasure cause, which
    no later extraction replaces; and each memory version holding its text redacted as
    `memory.redact` leaves a version, the typed records `restamp_kept` scrubbed kept.
    A judgement leaves the memory versions any version it keeps as written holds, the
    current one's, which hold the live head, among them. Idempotent. Answers what it left,
    which the caller runs it again for: the edges the stamp left (one rewritten since its
    read), and a memory version `memory.redact` refuses as the row's live head, which
    only a head written since the judgement's read can be."""
    if not scrub:
        return 0
    # Decision statements: which record is active decides which quotes the stamp empties.
    with decision_reads():
        active = await records.active_decision_records(org, key[0], [key[4]])
    active_id = next((r.record_id for r in active if r.identity == key[1:4]), None)
    ids = sorted(scrub)
    await store.stamp_versions(org, key, ids, active_id=active_id, cause=ERASURE_CAUSE)
    with decision_reads():
        left = await store.unstamped(org, key, ids, active_id=active_id)
    versions = {v for held in scrub.values() for v in held}
    return left + await decision_purge.redact_decision_versions(
        org, key, versions, reason=ERASURE_SCRUB_REASON, redacted_by=redacted_by
    )


async def delete_proposals(org: str, key: MemoryKey, proposal_ids: Sequence[str]) -> int:
    """A kept decision's proposals that quote or link the person, deleted once the quotes
    of the edges supporting them are emptied under the erasure cause, as `scrub_versions`
    empties a scrubbed version's: a mined change stored as a proposal leaves its source's
    edge naming it. Answers the edges the stamp left (one rewritten since its read), with
    no proposal deleted, which the caller runs it again for."""
    if not proposal_ids:
        return 0
    await store.stamp_versions(org, key, proposal_ids, active_id=None, cause=ERASURE_CAUSE)
    with decision_reads():
        left = await store.unstamped(org, key, proposal_ids, active_id=None)
    if left:
        return left
    await purge_store.delete_proposals(org, key, proposal_ids)
    return 0


async def kept_residue(
    org: str, namespace: str, kept: Sequence[Kept], *, person_keys: Collection[str]
) -> dict[str, int]:
    """What the kept decisions of `namespace` still hold, by census key, PURGE_BATCH of
    them a statement: their scrubbed versions' texts and deleted proposals
    (`decision_scrub:<table>`) and, for those whose people fields were cleared, the rows
    still holding one of the person's keys (`decision_people:<table>`, the live memory
    rows under the derived shadow's name too); under the Postgres authority, the scrubbed
    memory versions' revisions there (`decision_scrub:pg:<table>`) and the live heads
    under either name still holding a people tag of theirs
    (`decision_people:pg:memory_current`). A table with none is absent."""
    pkeys = sorted(set(person_keys))
    out: dict[str, int] = defaultdict(int)
    for start in range(0, len(kept), PURGE_BATCH):
        page = kept[start : start + PURGE_BATCH]
        held = sorted({(k.key, v) for k in page for versions in k.scrub.values() for v in versions})
        left = await purge_store.scrub_left(
            org,
            namespace,
            sorted({k.key[4] for k in page if k.scrub}),
            sorted({rid for k in page for rid in k.scrub}),
            held,
            sorted({(k.key, p) for k in page for p in k.proposals}),
        )
        cleared = sorted({k.key[4] for k in page if k.clear})
        for table, n in left.items():
            out[f"decision_scrub:{table}"] += n
        for table, n in (await purge_store.people_left(org, namespace, cleared, pkeys)).items():
            out[f"decision_people:{table}"] += n
        if not pg.enabled():
            continue
        ids = await purge_store.version_ids(org, held)
        revisions = [((org, *k), mid, v) for (k, v), mid in sorted(ids.items())]
        for table, n in (await pg_memory.text_left((), revisions)).items():
            out[f"decision_scrub:pg:{table}"] += n
        if cleared and pkeys:
            out["decision_people:pg:memory_current"] += await pg_memory.tagged_left(
                org, namespace, cleared, key_tags(pkeys)
            )
    return {t: n for t, n in out.items() if n}
