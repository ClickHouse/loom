"""The decisions mined from meetings and chats that quote or name one person: what a
speaker preview lists (docs/architecture/speaker-erasure.md).

A decision quotes the person when one of its quotes is a turn of theirs in the map of the
revision its edge cites (the head's, or a version below the head a speaker erasure reads),
a quote names one of their labels as its speaker, or any of its texts holds a run of the
person's words (`speaker_match.quoted_runs`). It names the person when, not quoting, a
text names them (`speaker_match.names_person`). Decisions copied into other namespaces are
found too: the caller decides which it may list.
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
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from server.core import pg
from server.core.datetimes import to_naive_utc_second
from server.core.ifc import copied_class
from server.erasure.domain.person_hash import Needles
from server.erasure.domain.speaker_match import CODE_HOST_KIND, names_person, quoted_runs
from server.knowledge.domain.discussion import normalize_name, speaker_key
from server.memory.app import decision_purge
from server.memory.app.decision_lineage import frozen_by, served
from server.memory.app.decisions import parse_record_json
from server.memory.domain.decision_statement import alternatives
from server.memory.domain.lineage import LineageEdge, MemoryKey, parse_pr_citation
from server.memory.domain.trust import row_content_sha256
from server.memory.store import MemoryRow, memory_rows_by_identity_keys, pg_memory, records
from server.memory.store import decision_purge as purge_store
from server.memory.store import decision_sources as store

_SERVED_EDGES = ("live", "kept")
_EPOCH = datetime(1970, 1, 1)
OUTCOME_CHARS = 200  # not a setting: wire contract of a listed outcome
# A change of a repository: its number and its merge time, naive UTC to the second.
Change = tuple[int, datetime]
PR_EDGES_PAGE = 1_000  # not a setting: edges held in memory at once by one read


@dataclass(frozen=True, slots=True)
class FoundDecision:
    key: MemoryKey  # (namespace, agent, user_id, session_id, memory_key)
    memory_id: str
    outcome: str  # the first OUTCOME_CHARS characters
    source_uri: str
    frozen_by: str  # why the row stays when its document leaves, '' when it does not
    quoting: bool
    naming: bool
    # The row's class when it was copied from outside Loom (`copied_class`), else ''.
    source_class: str = ""
    # The addresses of the judged documents its served edges cite: its own sources there.
    sources: tuple[str, ...] = ()
    # (address, text) of each of its quotes that is the person's turn or names their
    # label, which may hold fewer words than a run: what a record of it keeps of them.
    turn_quotes: tuple[tuple[str, str], ...] = ()
    # The person's runs of words its texts hold: what a record of it keeps of them beside
    # `turn_quotes`, as no preview may have recorded its sources' runs.
    runs: frozenset[tuple[str, ...]] = frozenset()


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


async def _rows(org: str, keys: Collection[MemoryKey]) -> dict[MemoryKey, MemoryRow]:
    found = await memory_rows_by_identity_keys([(org, *k) for k in keys])
    return {k6[1:]: row for k6, row in found.items() if served(row)}


async def _by_namespace(
    org: str, keys: Iterable[MemoryKey]
) -> AsyncIterator[tuple[str, list[MemoryKey], dict[MemoryKey, dict[str, object]]]]:
    """Per namespace of `keys`, in order: its keys, sorted, and key -> the parsed active
    record of each that has one. One record read a namespace."""
    by_ns: dict[str, list[MemoryKey]] = defaultdict(list)
    for k in keys:
        by_ns[k[0]].append(k)
    for ns, found in sorted(by_ns.items()):
        active = await records.active_decision_records(org, ns, sorted({k[4] for k in found}))
        record_of = {
            (ns, *r.identity, r.memory_key): parse_record_json(r.record_json) for r in active
        }
        yield ns, sorted(found), record_of


async def find_decisions(
    org: str,
    doc_namespace: str,
    runs: Mapping[str, set[tuple[str, ...]]],
    *,
    person_labels: Mapping[str, frozenset[str]],
    person_turn_ids: Mapping[tuple[str, int], frozenset[int]],
    needles: Needles,
    include_naming: bool,
    edges: Sequence[LineageEdge] | None = None,
) -> list[FoundDecision]:
    """The served decisions mined from the documents of `runs` (address -> the person's
    runs of words in it) that quote the person, and with `include_naming` those that name
    them without quoting. `person_turn_ids`: (address, revision) -> the person's turns in
    the map of that revision. `edges`: what `served_edges` answered for documents that
    include those of `runs`, when the caller read them already. One edge read unless given,
    one row read, then per namespace of the decisions one record read and one author
    read."""
    if edges is None:
        edges = await served_edges(org, doc_namespace, list(runs))
    by_key: dict[MemoryKey, list[LineageEdge]] = defaultdict(list)
    for e in edges:
        if e.source_uri in runs:
            by_key[e.key].append(e)
    if not by_key:
        return []
    rows = await _rows(org, by_key)
    found: list[FoundDecision] = []
    async for ns, keys, record_of in _by_namespace(org, rows):
        authors = await store.content_authors(
            org, ns, [(rows[k].memory_key, row_content_sha256(rows[k])) for k in keys]
        )
        for k in keys:
            found.extend(
                _judged(
                    k,
                    rows[k],
                    record_of.get(k, {}),
                    by_key[k],
                    authors.get(k[4]),
                    runs,
                    person_labels,
                    person_turn_ids,
                    needles,
                    include_naming,
                )
            )
    return found


def _judged(
    key: MemoryKey,
    row: MemoryRow,
    record: dict[str, object],
    edges: Sequence[LineageEdge],
    author: str | None,
    runs: Mapping[str, set[tuple[str, ...]]],
    person_labels: Mapping[str, frozenset[str]],
    person_turn_ids: Mapping[tuple[str, int], frozenset[int]],
    needles: Needles,
    include_naming: bool,
) -> list[FoundDecision]:
    texts = _texts(record, edges)
    person_runs = set().union(*(runs.get(e.source_uri, set()) for e in edges))
    turn_quotes = _turn_quotes(edges, person_labels, person_turn_ids)
    quoted = quoted_runs(texts, person_runs)
    quoting = bool(turn_quotes or quoted)
    naming = not quoting and include_naming and names_person(texts, needles)
    if not (quoting or naming):
        return []
    edge = next((e for e in edges if e.state == "kept"), edges[0])
    outcome = str(record.get("outcome") or "") or _value_text(row)
    return [
        FoundDecision(
            key=key,
            memory_id=row.memory_id,
            outcome=outcome[:OUTCOME_CHARS],
            source_uri=edge.source_uri,
            frozen_by=frozen_by(row, edge, content_author=author),
            quoting=quoting,
            naming=naming,
            source_class=copied_class(row.source_class),
            sources=tuple(sorted({e.source_uri for e in edges})),
            turn_quotes=turn_quotes,
            runs=quoted,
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
    out: dict[MemoryKey, list[str]] = {}
    async for _ns, found, record_of in _by_namespace(org, rows):
        for k in found:
            serving = [e for e in edges.get(k, ()) if e.state in _SERVED_EDGES]
            out[k] = _texts(record_of.get(k, {}), serving)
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
        own = [e for e in edges if e.doc_namespace == key[0] and e.origin in ("meeting", "chat")]
        if own:
            best = max(own, key=lambda e: (e.state in _SERVED_EDGES, e.changed_at or _EPOCH))
            out[key] = best.source_uri
    return out


def _value_text(row: MemoryRow) -> str:
    value = row.value
    if isinstance(value, dict):
        return str(value.get("outcome") or "")
    return value if isinstance(value, str) else ""


__all__ = [
    "OUTCOME_CHARS",
    "FoundDecision",
    "cited_documents",
    "cited_revisions",
    "citing_counts",
    "find_decisions",
    "served_edges",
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
                saga=erasure_id,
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


async def _pr_edges(org: str, doc_namespace: str) -> AsyncIterator[list[LineageEdge]]:
    """The edges citing a PR's description in `doc_namespace`, a page at a time."""
    after = store.FIRST_PR_EDGE
    while page := await store.pr_edges(org, doc_namespace, after=after, limit=PR_EDGES_PAGE):
        yield page
        if len(page) < PR_EDGES_PAGE:
            return
        after = (*page[-1].key, page[-1].source_uri)


async def read_back(
    org: str,
    doc_namespace: str,
    cited: Collection[str],
    has_uid: Callable[[str, str], bool],
) -> list[MemoryKey]:
    """The decisions read back from the changes one person authored in `doc_namespace`, in
    any namespace: a person erasure purges them. An edge that names its change's author
    (`name_authors`) is the person's when the author is (`has_uid`, of a source kind and
    an id), whatever its state, so the erasure leaves no edge naming them; another is
    while it serves its decision and its address, compared without case as the code host
    compares names, is one of `cited`: the lower-cased citations (`pr_citation`) of the
    changes the stored history says the person authored."""
    found: set[MemoryKey] = set()
    async for page in _pr_edges(org, doc_namespace):
        for e in page:
            if e.speaker_keys:
                uids = (k.split(":", 2) for k in e.speaker_keys if k.startswith("uid:"))
                mine = any(has_uid(kind, ident) for _uid, kind, ident in uids)
            else:
                mine = e.state in _SERVED_EDGES and e.source_uri.lower() in cited
            if mine:
                found.add(e.key)
    return sorted(found)


def author_key(login: str) -> str:
    """The person key an edge holds of its change's author."""
    return speaker_key("uid", f"{CODE_HOST_KIND}:{login}")


async def name_authors(
    org: str,
    doc_namespace: str,
    repository: str,
    authors: Callable[[list[int]], Awaitable[Mapping[Change, str]]],
) -> bool:
    """Write, on each edge of `doc_namespace` citing a change of `repository` (lower-cased)
    and naming no author yet, the author `authors` answers for the change, as the person key
    of their code-host login: for a history about to be deleted, whose rows alone tied the
    decision to its author. The history is `repository`'s alone, so an edge citing another is
    left without an author: a number and a merge time do not say whose change it is. A change
    is its number and its merge time, which the edge holds as its item time. The key goes
    with the edge, which the author's erasure (`read_back`) and the namespace's both
    delete. A change whose author `authors` does not know is left as it is. False when an
    edge moved since it was read, and was not written."""
    whole = True
    async for page in _pr_edges(org, doc_namespace):
        of: list[tuple[LineageEdge, Change]] = []
        for e in page:
            cited = None if e.speaker_keys else parse_pr_citation(e.source_uri)
            if cited is not None and e.item_time and cited.repo.lower() == repository:
                of.append((e, (cited.number, to_naive_utc_second(e.item_time))))
        logins = await authors(sorted({number for _edge, (number, _at) in of}))
        pairs = [(e, author_key(login)) for e, change in of if (login := logins.get(change))]
        whole = await store.set_person_key(pairs) == len(pairs) and whole
    return whole


async def authors_named(
    org: str,
    doc_namespaces: Sequence[str],
    logins: Sequence[str],
    *,
    limit: int,
    where: str = "",
    params: Mapping[str, Any] | None = None,
) -> dict[str, list[str]]:
    """namespace -> each of `logins` as an edge names it (`name_authors`), for those of
    `doc_namespaces` holding one, at most `limit`, within the view `where` and `params`
    name: what `person_rows.authors_by_namespace` answers of the stored histories."""
    prefix = f"uid:{CODE_HOST_KIND}:"
    keys = [f"{prefix}{login.strip()}" for login in logins if login.strip()]
    found = await store.keyed_namespaces(
        org, doc_namespaces, keys, limit=limit, where=where, params=params
    )
    return {ns: [k.removeprefix(prefix) for k in held] for ns, held in found.items()}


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
