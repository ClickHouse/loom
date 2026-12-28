"""Mined decisions moved between the two stores of their collection when a source's path
changes (docs/architecture/decision-lineage.md, Path changes).

A per-item source's decisions live in its collection's mirror; a collection-wide source's
in the collection. When a source switches from per-item to collection-wide (`widen`), its
unreviewed decisions retire, and the new scope mines them again from the copies the
switch sends, while a decision a person stood behind moves into the collection with its
memory id, key and history (`move`). The dry run of the switch counts both from lineage
(`dry_run`). Only a decision every live or kept edge of which comes from the source's
documents is counted, retired or moved: one another source also supports stays where it
is.

A move holds the decision's review lease from its first copy to the source's purge, so a
review, an attestation, a placement, the cascade or mining waits for it. It writes the
target first and deletes the source last. It is refused while the target holds another
decision at the key or the target's blacklist refuses the decision's active record, and
left `busy` while ClickHouse lacks a version or a record the Postgres authority holds of
the key. It writes the decision's records (`records.copy_records`), every memory version
as stored through the authority's own insert, its search documents and chunks through
their writers, its proposals, then the rows no other writer owns, each counted against
the source's, and, last, its edges (`server/memory/store/decision_moves.py`). The lineage
link set is then sent under the decision's new owner, with the scope links it held, and
the decision purge removes every row of the key in the source namespace; its deletes run
only while the source's head stands at the newest version the copy read, checked inside
the fence that holds the key's writes back (`decision_purge.purge_keys`'s `held_at`), so a
pin or an outcome, which take no review lease, written since the copy leaves the key
`busy`. A confirmed move leaves a hash-only `decision.version` audit row (action `moved`).
`MOVE_TABLES` says what becomes of each table the purge deletes from.

A move that stops after its copy began and before the source's deletes ran removes what it
copied under the same leases (`_remove_held_strays`), and a widening removes, under the
review leases, a copy such a removal left of a decision that stays in the mirror. A
repeat copies only what the target lacks or the source wrote since, so a move stopped
between its copies and its purge completes with no duplicate; a widening also purges a
move whose source rows are already gone. A widening starts new retires and moves for
`WIDEN_BUDGET_S` and leaves the rest to the next assignment.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Collection, Mapping
from dataclasses import dataclass, field
from typing import Any, Final, Literal

from fastapi import HTTPException

from server.core import pg
from server.core.background import bounded_gather
from server.core.ch import decision_reads, get_client, own_write_reads
from server.core.errors import OverloadedError
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.memory.app import (
    decision_current,
    decision_gates,
    decision_lineage_links,
    decision_purge,
    records,
)
from server.memory.app import decision_lineage_write as placing
from server.memory.app.decision_lineage import decision_frozen_reason, memory_key_of, served
from server.memory.app.decision_review import review_lease
from server.memory.app.decisions import parse_record_json
from server.memory.app.provenance import acting_as, writer_actor
from server.memory.domain.decision_lineage_links import ScopeLink
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.lineage import (
    EXTRACTOR_AGENT,
    EXTRACTOR_WRITER,
    SUPPORTING_STATES,
    LineageEdge,
    MemoryKey,
    own_edges,
)
from server.memory.domain.record_kinds import KINDS
from server.memory.domain.trust import row_content_sha256
from server.memory.store import (
    MemoryRow,
    build_memory_version_row,
    decision_sources,
    fetch_version_rows,
    insert_embedding_rows,
    insert_memory_versions,
    memory_rows_by_identity_keys,
    pg_memory,
)
from server.memory.store import decision_moves as store
from server.memory.store import decision_purge as purge_store
from server.memory.store.refusals import insert_content_rows

log = logging.getLogger(__name__)

MoveClass = Literal["copied", "rederived", "dropped"]

# What a move does with each table the decision purge deletes from, which is how the
# source side of a move goes (tests/unit/test_decision_move_tables.py pins the keys to
# `DECISION_PURGE_TABLES`): `copied`, written at the target before the purge; `rederived`,
# rebuilt at the target by the path that builds them from the copied rows; `dropped`,
# deleted at the source and built again when they are next needed.
MOVE_TABLES: Final[Mapping[str, tuple[MoveClass, str]]] = {
    "pg:loom.memory_current": (
        "copied",
        "the head, by the authority's insert of every version (insert_memory_versions)",
    ),
    "pg:loom.memory_deliveries": (
        "copied",
        "the deliveries of the copied versions, committed by that same insert",
    ),
    "pg:loom.memory_unconfirmed": (
        "dropped",
        "markers of revisions whose delivery is unconfirmed; the target's insert writes its own",
    ),
    "pg:loom.memory_usage_counters": (
        "dropped",
        "usage counters, folded again from the target's own use",
    ),
    "pg:loom.memory_journal": (
        "dropped",
        "the source's journal rows; the target's insert journals the copied versions",
    ),
    "pg:loom.memory_vector_stage": (
        "dropped",
        "vectors staged for the source's revisions; the copied search documents carry them",
    ),
    "pg:loom.memory_redactions": (
        "dropped",
        "the record of a redaction of a source revision, whose copy holds its redacted text",
    ),
    "pg:loom.content_keys": (
        "dropped",
        "the source namespace's content keys; the target's insert seals under its own",
    ),
    "pg:loom.records": (
        "copied",
        "the key's head, as the target's head in copy_records' transaction",
    ),
    "pg:loom.record_fields": ("copied", "the head's field rows, with it"),
    "pg:loom.jobs": (
        "dropped",
        "the source's pending sends; copy_records reads only once none owes the key a row",
    ),
    "loom.memory_embeddings": (
        "copied",
        "the search documents, by insert_embedding_rows, so no provider is called",
    ),
    "loom.memory_vectors": (
        "rederived",
        "the vector index's copies, written by insert_embedding_rows with the documents",
    ),
    "loom.memory_vectors_staging": (
        "rederived",
        "a rebuild's staging copies, filled from the copied search documents",
    ),
    "loom.memory_chunk_vectors": (
        "rederived",
        "the chunk index's copies, written by insert_content_rows with the chunks",
    ),
    "loom.memory_chunk_vectors_staging": (
        "rederived",
        "a rebuild's staging copies, filled from the copied chunks",
    ),
    "loom.memory_ivf": ("rederived", "clusters the ivf build fills from the copied vectors"),
    "loom.memory_chunk_ivf": (
        "rederived",
        "clusters the chunk ivf build fills from the copied chunk vectors",
    ),
    "loom.memory_records": ("copied", "every record of the key, by copy_records"),
    "loom.memory_record_versions": (
        "copied",
        "by memory_record_versions_mv, from copy_records' inserts",
    ),
    "loom.memory_record_fields": ("copied", "the records' field rows, by copy_records"),
    "loom.memory_record_conflicts": (
        "dropped",
        "conflicts between field values, found again by the key's next record write",
    ),
    "loom.memory_chunks": ("copied", "a long value's chunks, by insert_content_rows"),
    "loom.memory_doc_stats": ("copied", "lexical statistics, by key"),
    "loom.memory_reinforcement": ("copied", "the reinforcement row, by key"),
    "loom.entity_type_rows": (
        "dropped",
        "graph rows of the namespace's entities, built again by the decision's next write;"
        " the moved rows keep their entity names",
    ),
    "loom.entity_edge_rows": ("dropped", "graph rows, as entity_type_rows"),
    "loom.entity_triple_rows": ("dropped", "graph rows, as entity_type_rows"),
    "loom.entity_edge_memories": ("dropped", "graph key links, as entity_type_rows"),
    "loom.entity_triple_memories": ("dropped", "graph key links, as entity_type_rows"),
    "loom.entity_edges": ("dropped", "graph edges of the source namespace, as entity_type_rows"),
    "loom.entity_triples": (
        "dropped",
        "graph triples of the source namespace, as entity_type_rows",
    ),
    "loom.entity_vectors": ("dropped", "entity vectors, as entity_type_rows"),
    "loom.entity_canonical_map": ("dropped", "the source namespace's name map"),
    "loom.entity_name_keys": ("dropped", "the source namespace's blocking keys"),
    "loom.entity_degree": ("dropped", "the source namespace's degree rows"),
    "loom.entity_decisions": ("dropped", "the source namespace's one-time pass entries"),
    "loom.memory_categories": (
        "dropped",
        "category links to the source namespace's categories, as entity_type_rows",
    ),
    "loom.derived_facts": ("dropped", "facts derived from the value, as entity_type_rows"),
    "loom.memory_code_links": ("copied", "code links, by memory id"),
    "loom.memory_event_refs": ("copied", "event references, by memory id"),
    "loom.memory_change_requests": ("copied", "what agents asked to change, by memory id"),
    "loom.memory_instruction_refs": ("copied", "instruction references, by memory id"),
    "loom.memory_belief_sources": ("copied", "belief sources, by memory id"),
    "loom.code_answers": ("dropped", "cached answers, answered again on demand"),
    "loom.memory_ask_precedents": ("dropped", "cached precedents, found again on demand"),
    "loom.memory_versions": (
        "copied",
        "by memory_versions_mv, from the inserts of every memory version",
    ),
    "loom.decision_proposals": (
        "copied",
        "every proposal, its record JSON's scope keys set as the records'",
    ),
    "loom.decision_rederivations": (
        "copied",
        "the pending re-derivations; one that ended stays with its removal's counts",
    ),
    "loom.decision_reviews": ("copied", "review records, by memory id, each once"),
    "loom.memory": ("copied", "every version, by insert_memory_versions"),
    "loom.decision_sources": ("copied", "every edge, its scope set as the records', last"),
}

# The record keys a widening sets: a decision of the whole collection names no list
# origin and no governing item.
WIDENED: Final[Mapping[str, str]] = {"scope": "", "origin_item": ""}
# not a setting: how long one `move` waits for its source side's purge to be confirmed
# (its mutations are never awaited); a key past it is named as left
PURGE_WAIT_S: Final = 30.0
# not a setting: how long one widening starts new retires and moves, the purge's waits
# included; what it did not start is left for the next assignment
WIDEN_BUDGET_S: Final = 20.0
# not a setting: the decisions retired or copied at once
MOVES_AT_ONCE: Final = 8
# not a setting: the decisions one purge removes from the source, their leases held at once
MOVES_A_PURGE: Final = 32
# not a setting: how long a move waits for a decision's review lease before it leaves it
LEASE_WAIT_S: Final = 1.0
# The pass a move's purge names on the source's edges.
_PASS: Final = "decision.move"


@dataclass(frozen=True, slots=True)
class MoveCounts:
    """What a switch of a source's path does with the decisions mined from its documents:
    those a person stood behind move with the documents (`move`), the rest retire."""

    move: int = 0
    retire: int = 0


@dataclass(frozen=True, slots=True)
class Moved:
    """One decision's move: `left` is '' once the target holds it whole and the source
    none of it, else why it stopped: `busy` (a lease, a pending send, or a write since the
    copy), `refused`, `gone`, `purging` (the source's purge not yet confirmed), `failed`,
    or `later` (past a widening's budget)."""

    memory_key: str
    left: str = ""


@dataclass(slots=True)
class Widened:
    """What a widening did with a source's decisions: the keys retired, moved, and left
    with the reason."""

    retired: list[str] = field(default_factory=list)
    moved: list[str] = field(default_factory=list)
    left: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _Judged:
    """A decision of a source's documents: its served head, its own live and kept edges,
    and why a person or a process stands behind it ('' for none)."""

    row: MemoryRow
    edges: list[LineageEdge]
    frozen: str


@dataclass(frozen=True, slots=True)
class _Copied:
    """One decision's copy: `left` '' with the newest source version it holds and the
    scope links the decision held at the source, or why it stopped; `wrote` once it may
    have written at the target."""

    left: str = ""
    version: int = 0
    links: list[ScopeLink] = field(default_factory=list)
    wrote: bool = False


def _key(namespace: str, memory_key: str) -> MemoryKey:
    return (namespace, *EXTRACTOR_WRITER, memory_key)


def _of_source(edge: LineageEdge, namespace: str, source_name: str) -> bool:
    return edge.doc_namespace == namespace and edge.source_name == source_name


async def _heads(
    org: str, namespace: str, keys: Collection[str], *, tombstoned: bool = True
) -> dict[str, MemoryRow]:
    """The extractor's newest row of each of `keys` in `namespace` (a tombstone too, unless
    not `tombstoned`), read sequentially through the memory authority; a key with none is
    absent."""
    if not keys:
        return {}
    idents = {(org, *_key(namespace, k)): k for k in keys}
    with decision_reads(), own_write_reads():
        rows = await memory_rows_by_identity_keys(
            list(idents), sequential=True, include_tombstoned=tombstoned
        )
    return {idents[i]: row for i, row in rows.items()}


async def _source_keys(org: str, namespace: str, source_name: str) -> list[str]:
    """The keys of the extractor's decisions of `namespace` with a live or kept edge from
    a document of `source_name` there."""
    with decision_reads(), own_write_reads():
        return await store.source_keys(org, namespace, source_name, SUPPORTING_STATES)


async def _judge(
    org: str, namespace: str, source_name: str, keys: Collection[str]
) -> dict[str, _Judged]:
    """Each of `keys` whose extractor head in `namespace` is served and holds a live or
    kept own edge, every one of which comes from the source's documents there, with why
    it is frozen (`decision_frozen_reason`; `unknown` when the author of its content was
    not read, which keeps it)."""
    heads = await _heads(org, namespace, keys, tombstoned=False)
    wanted = {k: _key(namespace, k) for k, row in heads.items() if served(row)}
    if not wanted:
        return {}
    with decision_reads(), own_write_reads():
        edges = await decision_sources.edges_of_decisions(org, list(wanted.values()))
    standing: dict[str, tuple[MemoryRow, list[LineageEdge]]] = {}
    for k, m in wanted.items():
        row = heads[k]
        own = [
            e
            for e in own_edges(str(row.memory_id), edges.get(m, []))
            if e.state in SUPPORTING_STATES
        ]
        if own and all(_of_source(e, namespace, source_name) for e in own):
            standing[k] = (row, own)
    if not standing:
        return {}
    held = await decision_current.held_versions_by_key(org, namespace, list(standing))
    with decision_reads():
        authors = await decision_sources.content_authors(
            org, namespace, [(k, row_content_sha256(row)) for k, (row, _) in standing.items()]
        )
    out: dict[str, _Judged] = {}
    for k, (row, own) in standing.items():
        active = next((r for r in held.get(k, []) if r.status == "active"), None)
        record = parse_record_json(active.record_json) if active is not None else {}
        edge = next((e for e in own if e.state == "kept"), own[0])
        out[k] = _Judged(
            row, own, decision_frozen_reason(row, record, edge, content_author=authors.get(k))
        )
    return out


async def dry_run(org: str, namespace: str, source_name: str) -> MoveCounts:
    """What a switch of the path of the source `source_name`, whose documents live in
    `namespace`, does with the decisions mined from them, counted from their live and
    kept edges from those documents, the rule a widening retires and moves by: `move`
    those a person confirmed, pinned or edited (or whose author was not read), `retire`
    the others. A count of this moment: mining changes it."""
    keys = await _source_keys(org, namespace, source_name)
    judged = await _judge(org, namespace, source_name, keys)
    move = sum(1 for j in judged.values() if j.frozen)
    return MoveCounts(move=move, retire=len(judged) - move)


async def _audit(inp: Any) -> None:
    """The audit row of an in-process `memory.delete_version`, as the transport writes
    it for a call: the writer actor and the input as `audit.input_subject` shapes it.
    Best effort, as there."""
    from server.observability import audit

    await audit.emit(
        "memory.delete_version",
        org=inp.org,
        namespace=inp.namespace,
        actor=writer_actor("-"),
        subject=audit.input_subject(inp),
    )


async def _retire(
    org: str, namespace: str, source_name: str, memory_key: str, memory_id: str
) -> str:
    """Retire one unreviewed decision under its review lease, read again there: its live
    own edges dropped first, so its tombstone never reads as a person's delete, then the
    row withdrawn at the version read (no refusal, so the new scope may mine the same
    words again) and its pending proposals superseded. `retired`; `kept` when a person
    stood behind it since, so it moves; `left` when it changed otherwise. Its edges are
    written back whenever its tombstone did not land, a delete that raised included."""
    from server.memory.api.models_crud import MemoryDeleteVersionInput
    from server.memory.app.handlers import handle_memory_delete_version

    async with review_lease(org, memory_id):
        judged = (await _judge(org, namespace, source_name, [memory_key])).get(memory_key)
        if judged is None or str(judged.row.memory_id) != memory_id:
            return "left"
        if judged.frozen:
            return "kept"
        dropped = await decision_sources.drop_edges(org, judged.edges, wait=True)
        inp = MemoryDeleteVersionInput(
            org=org,
            namespace=namespace,
            agent=EXTRACTOR_AGENT,
            memory_key=memory_key,
            version=judged.row.version,
            withdraw_version=True,
        )
        try:
            tombstoned = (await handle_memory_delete_version(inp)).tombstoned
        except Exception:
            # The row may still be served: the cascade finds a decision by its edges.
            with own_write_reads():
                head = await decision_lineage_links.head(org, namespace, memory_key)
            if head is not None and served(head):
                await decision_sources.write_edges(dropped, at_read=True)
            raise
        if not tombstoned:
            await decision_sources.write_edges(dropped, at_read=True)
            return "left"
        await _audit(inp)
        await placing.supersede_pending(org, memory_key_of(judged.row))
    return "retired"


async def _retire_judged(
    org: str, namespace: str, source_name: str, judged: Mapping[str, _Judged], *, until: float
) -> tuple[list[str], dict[str, str]]:
    """Retire the unreviewed of `judged` (`_retire`), none started past `until`: the keys
    retired, and every other judged decision with what it is, `kept` (a person stands
    behind it: it moves), `left` or `later`."""

    async def retire(memory_key: str) -> str:
        if time.monotonic() >= until:
            return "later"
        memory_id = str(judged[memory_key].row.memory_id)
        return await _retire(org, namespace, source_name, memory_key, memory_id)

    unreviewed = sorted(k for k, j in judged.items() if not j.frozen)
    got = await bounded_gather(
        MOVES_AT_ONCE, (retire(k) for k in unreviewed), return_exceptions=True
    )
    retired: list[str] = []
    others: dict[str, str] = {k: "kept" for k, j in judged.items() if j.frozen}
    for k, outcome in zip(unreviewed, got, strict=True):
        if isinstance(outcome, BaseException):
            log.warning("decision %s/%s not retired: %s", namespace, k, outcome)
            others[k] = "left"
        elif outcome == "retired":
            retired.append(k)
        else:
            others[k] = outcome
    return retired, others


async def _strays(
    org: str, memory_keys: Collection[str], *, from_store: str, to_store: str
) -> set[str]:
    """The keys of `memory_keys` whose target holds rows a move copied from the source,
    whole or in part: a row under a memory id the source's versions of the key held, or a
    record whose id the source's records of the key hold. Ids are kept by a copy and drawn
    afresh by every other write, so no other decision's rows match."""
    keys = sorted(memory_keys)
    if not keys:
        return set()
    ids_there = await purge_store.incarnations(org, to_store, keys)
    records_there = await purge_store.record_ids(org, to_store, keys)
    held = sorted(set(ids_there) | set(records_there))
    if not held:
        return set()
    ids = await purge_store.incarnations(org, from_store, held)
    held_records = await purge_store.record_ids(org, from_store, held)
    return {
        k
        for k in held
        if ids_there.get(k, set()) & ids.get(k, set())
        or records_there.get(k, set()) & held_records.get(k, set())
    }


async def _remove_held_strays(
    org: str, memory_ids: Mapping[str, str], *, from_store: str, to_store: str
) -> None:
    """Purge from the target what a move copied of the decisions `memory_ids` (key -> the
    memory id whose review lease the caller holds) that the source still holds under that
    id (`_strays`): a move that stopped before the source's deletes ran. A target head past
    the source's version, a write made there since the copy, keeps its rows, as does one
    written while the purge waits for its fence (`decision_purge.HeadsMoved`). Best effort,
    logged: the next widening looks again."""
    try:
        heads = await _heads(org, from_store, memory_ids)
        held = [k for k, h in heads.items() if str(h.memory_id) == memory_ids[k]]
        strays = await _strays(org, held, from_store=from_store, to_store=to_store)
        there = await _heads(org, to_store, strays)
        left = sorted(k for k in strays if k not in there or there[k].version <= heads[k].version)
        versions = {k: int(there[k].version) for k in left if k in there}
        while left:
            try:
                await decision_purge.purge_keys(
                    org,
                    [_key(to_store, k) for k in left],
                    identity=purge_store.EXTRACTOR,
                    lineage=True,
                    cause="moved",
                    pass_id=_PASS,
                    vectors="now",
                    held_at=versions,
                )
                return
            except decision_purge.HeadsMoved as e:
                left = [k for k in left if k not in e.keys]
    except Exception as e:  # noqa: BLE001 — a copy left behind is removed by the next widening
        log.warning("decisions of %s: copies in %s not removed: %s", from_store, to_store, e)


async def _remove_strays(
    org: str, memory_keys: Collection[str], *, from_store: str, to_store: str
) -> None:
    """`_remove_held_strays` for those of `memory_keys` whose target holds a copy, under
    their review leases, taken here: a move holds them from its first copy through its
    purge, so no copy in progress is taken for one left behind. A key whose lease another
    holds is left to the next widening."""
    try:
        found = await _strays(org, memory_keys, from_store=from_store, to_store=to_store)
        heads = await _heads(org, from_store, found)
        ids = {k: str(h.memory_id) for k, h in heads.items()}
        if not ids:
            return
        async with _leased(org, ids) as taken:
            held = {k: ids[k] for k in taken}
            await _remove_held_strays(org, held, from_store=from_store, to_store=to_store)
    except Exception as e:  # noqa: BLE001 — a copy left behind is removed by the next widening
        log.warning("decisions of %s: copies in %s not removed: %s", from_store, to_store, e)


async def _copy_versions(
    org: str, head: MemoryRow, *, from_store: str, to_store: str
) -> tuple[int, set[str]]:
    """Every memory version of the decision `head` heads that the target lacks, oldest
    first, one insert each through the authority's own path, each as stored: its memory
    id, key, version, trace and expiry reason kept. The newest version of the source, and
    the memory ids its versions held. OverloadedError while the Postgres authority's
    journal holds a version of the key ClickHouse, which the versions are read from, does
    not hold yet."""
    memory_key = head.memory_key
    with decision_reads(), own_write_reads():
        versions = await store.memory_versions(org, from_store, memory_key)
        there = set(await store.memory_versions(org, to_store, memory_key))
    rows = await fetch_version_rows(
        org, from_store, [(memory_key, v) for v in versions], sequential=True
    )
    own = sorted(
        (r for r in rows if (r.agent, r.user_id, r.session_id) == EXTRACTOR_WRITER),
        key=lambda r: int(r.version),
    )
    ids = {str(r.memory_id) for r in own} | {str(head.memory_id)}
    if pg.enabled():
        journal = await pg_memory.key_versions((org, *_key(from_store, memory_key)), sorted(ids))
        if {v.version for v in journal} - set(versions):
            raise OverloadedError("a version of the decision is not in ClickHouse yet")
    for row in own:
        if int(row.version) not in there:
            copy = build_memory_version_row(
                row,
                namespace=to_store,
                source_trace=row.source_trace,
                expire_reason=row.expire_reason,
            )
            await insert_memory_versions([copy])
    return max((int(r.version) for r in own), default=0), ids


async def _copy_search(org: str, memory_key: str, *, from_store: str, to_store: str) -> None:
    """The key's search documents and a long value's chunks, again in the target through
    the paths that write their index copies with them."""
    with decision_reads(), own_write_reads():
        documents = await store.embedding_rows(org, from_store, memory_key)
        chunks = await store.chunk_rows(org, from_store, memory_key)
    if documents:
        await insert_embedding_rows([{**r, "namespace": to_store} for r in documents])
    if chunks:
        await insert_content_rows(
            get_client(), "loom.memory_chunks", [{**r, "namespace": to_store} for r in chunks]
        )


async def _copy_proposals(
    org: str, memory_key: str, *, from_store: str, to_store: str, set_keys: Mapping[str, Any]
) -> None:
    with decision_reads(), own_write_reads():
        rows = await store.proposal_rows(org, from_store, memory_key)
    await store.insert_proposals(
        [
            {
                **r,
                "namespace": to_store,
                "record_json": records.stored_record_json(
                    records.restamped_record(r["record_json"], set_keys)
                ),
            }
            for r in rows
        ]
    )


async def _copy_keyed(
    org: str, memory_key: str, ids: Collection[str], *, from_store: str, to_store: str, scope: str
) -> None:
    """The keyed copies of the key, the edges last and only once every other one wrote
    whole (`store.copy_rows`): RuntimeError naming what wrote short, so no edge marks the
    copy done."""
    with decision_reads(), own_write_reads():
        short = await store.copy_rows(
            org, memory_key, ids, from_namespace=from_store, to_namespace=to_store
        )
        if short:
            raise RuntimeError(f"copies written short: {', '.join(short)}")
        if not await store.copy_edges(
            org, memory_key, from_namespace=from_store, to_namespace=to_store, scope=scope
        ):
            raise RuntimeError("edges written short")


async def _blacklisted(org: str, memory_key: str, *, from_store: str, to_store: str) -> bool:
    """Whether the target's blacklist refuses the decision's active record, the check a
    decision's write runs (`check_version_blacklist`)."""
    from server.memory.app.decision import check_version_blacklist

    held = await decision_current.held_versions(org, from_store, memory_key)
    active = next((r for r in held if r.status == "active"), None)
    if active is None:
        return False
    try:
        await check_version_blacklist(org, to_store, parse_record_json(active.record_json))
    except HTTPException as e:
        if e.status_code != 422:
            raise
        return True
    return False


async def _write_target(
    org: str,
    head: MemoryRow,
    there: MemoryRow | None,
    *,
    from_store: str,
    to_store: str,
    set_keys: Mapping[str, Any],
) -> _Copied:
    """Steps one to three of a move of the decision `head` heads, under its review lease,
    which the caller holds: unless refused, its records, every memory version, its search
    documents, its proposals, the keyed rows and, last, its edges, with the scope links
    it holds at the source. Refused when the target's head `there` is another decision,
    or, where the target holds no head yet, when its blacklist refuses this one."""
    memory_key = head.memory_key
    if there is not None and str(there.memory_id) != str(head.memory_id):
        return _Copied("refused")
    try:
        if there is None and await _blacklisted(
            org, memory_key, from_store=from_store, to_store=to_store
        ):
            return _Copied("refused")
        links = await decision_lineage_links.scope_links(org, from_store, memory_key)
    except Exception as e:  # noqa: BLE001 — one decision's move must not stop the others
        log.warning("decision %s/%s not copied: %s", from_store, memory_key, e)
        return _Copied("busy" if isinstance(e, OverloadedError) else "failed")
    try:
        await records.copy_records(
            org, memory_key, from_namespace=from_store, to_namespace=to_store, set_keys=set_keys
        )
        version, ids = await _copy_versions(org, head, from_store=from_store, to_store=to_store)
        await _copy_search(org, memory_key, from_store=from_store, to_store=to_store)
        await _copy_proposals(
            org, memory_key, from_store=from_store, to_store=to_store, set_keys=set_keys
        )
        scope = str(set_keys.get("scope") or "")
        await _copy_keyed(
            org, memory_key, ids, from_store=from_store, to_store=to_store, scope=scope
        )
    except records.CopyRefused:
        return _Copied("refused")
    except OverloadedError:
        return _Copied("busy", wrote=True)
    except Exception as e:  # noqa: BLE001 — one decision's move must not stop the others
        log.warning("decision %s/%s not copied: %s", from_store, memory_key, e)
        return _Copied("failed", wrote=True)
    return _Copied(version=version, links=links, wrote=True)


async def _link(
    org: str, to_store: str, memory_key: str, memory_id: str, links: list[ScopeLink]
) -> bool:
    """The decision's lineage link set sent under its new owner, with the scope links it
    held, under its review lease, which the caller holds; whether it was sent. The purge
    erases the old owner's links, the one place the scope links are kept, so a key whose
    set was not sent is not purged."""
    try:
        if not await decision_lineage_links.ready():
            return False
        held = decision_lineage_links.Held(org, to_store, memory_key, memory_id)
        await held.send(add=links)
    except Exception as e:  # noqa: BLE001 — one decision's links must not stop the others
        log.warning("decision %s/%s: lineage links not sent: %s", to_store, memory_key, e)
        return False
    return True


async def _purge(
    org: str,
    from_store: str,
    memory_keys: Collection[str],
    *,
    until: float,
    held: Mapping[str, int] | None = None,
) -> tuple[set[str], set[str]]:
    """The source side of the moves of `memory_keys`: the decision purge of each in
    `from_store`, called again while some are not yet confirmed (its mutations are never
    awaited), until `until`. `held`: the newest version each key's copy read, under the
    review leases the caller holds, at which the purge finds its head or deletes nothing
    of it (`decision_purge.purge_keys`). The keys confirmed, and those whose head moved
    before any of their deletes ran: their copy lacks a write."""
    left = sorted(memory_keys)
    confirmed: set[str] = set()
    stale: set[str] = set()
    deleting = False  # a call ran its deletes: a head moved since is no copy's to remove
    delay = 0.5
    while left:
        try:
            done = await decision_purge.purge_keys(
                org,
                [_key(from_store, k) for k in left],
                identity=purge_store.EXTRACTOR,
                lineage=True,
                cause="moved",
                pass_id=_PASS,
                vectors="now",
                held_at=held,
            )
        except decision_purge.HeadsMoved as e:
            if not deleting:
                stale.update(e.keys)
            left = [k for k in left if k not in e.keys]
            continue
        deleting = True
        confirmed |= {k[4] for k in done}
        left = [k for k in left if k not in confirmed]
        if not left or time.monotonic() + delay > until:
            break
        await asyncio.sleep(delay)
        delay = min(delay * 2, 4.0)
    return confirmed, stale


async def _audit_moved(org: str, to_store: str, from_store: str, moved: Mapping[str, str]) -> None:
    """The hash-only audit row of each confirmed move (key -> its memory id)."""
    for memory_key, memory_id in sorted(moved.items()):
        await decision_current.audit_version(
            org,
            to_store,
            {
                "memory_key": memory_key,
                "action": "moved",
                "from_namespace": from_store,
                "memory_id": memory_id,
            },
        )


@contextlib.asynccontextmanager
async def _leased(org: str, memory_ids: Mapping[str, str]) -> AsyncIterator[set[str]]:
    """The review leases of the decisions `memory_ids` (key -> memory id) held for the
    block, taken one at a time in memory id order: the keys whose lease was taken, one
    another holds past `LEASE_WAIT_S` left out."""
    async with contextlib.AsyncExitStack() as stack:
        taken: set[str] = set()
        for memory_key, memory_id in sorted(memory_ids.items(), key=lambda kv: kv[1]):
            try:
                await stack.enter_async_context(review_lease(org, memory_id, wait_s=LEASE_WAIT_S))
            except OverloadedError:
                continue
            taken.add(memory_key)
        yield taken


async def _move_held(
    org: str,
    heads: Mapping[str, MemoryRow],
    *,
    from_store: str,
    to_store: str,
    set_keys: Mapping[str, Any],
    until: float,
) -> tuple[dict[str, str], list[str]]:
    """Steps one to five of the moves of `heads` (key -> its source head), under their
    review leases, which the caller holds: each read again there, its target written
    (`_write_target`), its link set sent, then the source purged at the version copied
    (`_purge`). Key -> '' for a move done, else why it stopped; and the keys whose copy
    began and whose source's deletes never ran, whose copy the caller removes."""
    now = await _heads(org, from_store, heads)
    out = {
        k: "busy"
        for k, h in heads.items()
        if k not in now or str(now[k].memory_id) != str(h.memory_id)
    }
    todo = {k: now[k] for k in heads if k not in out}
    there = await _heads(org, to_store, todo)
    got = await bounded_gather(
        MOVES_AT_ONCE,
        (
            _write_target(
                org,
                row,
                there.get(k),
                from_store=from_store,
                to_store=to_store,
                set_keys=set_keys,
            )
            for k, row in todo.items()
        ),
    )
    copies = dict(zip(todo, got, strict=True))
    out |= {k: c.left for k, c in copies.items() if c.left}
    undo = [k for k, c in copies.items() if c.left and c.wrote]
    copied = sorted(k for k, c in copies.items() if not c.left)
    sent = await bounded_gather(
        MOVES_AT_ONCE,
        (_link(org, to_store, k, str(todo[k].memory_id), copies[k].links) for k in copied),
    )
    linked = [k for k, ok in zip(copied, sent, strict=True) if ok]
    out |= {k: "busy" for k in copied if k not in linked}
    undo += [k for k in copied if k not in linked]
    versions = {k: copies[k].version for k in linked}
    confirmed, stale = await _purge(org, from_store, linked, until=until, held=versions)
    out |= {k: "" if k in confirmed else "busy" if k in stale else "purging" for k in linked}
    await _audit_moved(
        org, to_store, from_store, {k: str(todo[k].memory_id) for k in sorted(confirmed)}
    )
    return out, undo + sorted(stale)


async def _finish_gone(
    org: str, memory_keys: Collection[str], *, from_store: str, to_store: str, until: float
) -> dict[str, str]:
    """The moves of `memory_keys`, keys with no row left at the source: one whose copy
    landed at the target (the target holds a live or kept edge under a memory id the
    source's edges of the key name) had its purge sent and not confirmed, and only that
    purge is finished; any other is `gone`."""
    if not memory_keys:
        return {}
    with decision_reads(), own_write_reads():
        landed = await store.copied_keys(
            org, memory_keys, from_namespace=from_store, to_namespace=to_store
        )
    out = {k: "gone" for k in memory_keys if k not in landed}
    if landed:
        confirmed, _ = await _purge(org, from_store, landed, until=until)
        out |= {k: "" if k in confirmed else "purging" for k in landed}
        heads = await _heads(org, to_store, confirmed)
        await _audit_moved(
            org, to_store, from_store, {k: str(h.memory_id) for k, h in heads.items()}
        )
    return out


async def _move_keys(
    org: str,
    memory_keys: Collection[str],
    *,
    from_store: str,
    to_store: str,
    set_keys: Mapping[str, Any],
    until: float,
) -> dict[str, str]:
    """`move` for each of `memory_keys`, their leases held together, with one purge of the
    source for them all; a copy that began and whose source's deletes never ran is then
    removed under the same leases (`_remove_held_strays`). Key -> '' for a move done, else
    why it stopped."""
    heads = await _heads(org, from_store, memory_keys)
    out = await _finish_gone(
        org,
        [k for k in memory_keys if k not in heads],
        from_store=from_store,
        to_store=to_store,
        until=until,
    )
    if not heads:
        return out
    try:
        async with _leased(org, {k: str(h.memory_id) for k, h in heads.items()}) as taken:
            out |= {k: "busy" for k in heads if k not in taken}
            moved, undo = await _move_held(
                org,
                {k: heads[k] for k in sorted(taken)},
                from_store=from_store,
                to_store=to_store,
                set_keys=set_keys,
                until=until,
            )
            out |= moved
            if undo:
                held = {k: str(heads[k].memory_id) for k in undo}
                await _remove_held_strays(org, held, from_store=from_store, to_store=to_store)
    except Exception as e:  # noqa: BLE001 — a lease lost or a purge that raised: the next widening finishes or removes the copies
        log.warning("decisions of %s not moved: %s", from_store, e)
        out |= {k: "failed" for k in heads if k not in out}
    return out


async def move(
    org: str,
    memory_key: str,
    *,
    from_store: str,
    to_store: str,
    set_keys: Mapping[str, Any],
) -> Moved:
    """Move the extractor's decision `memory_key` from `from_store` to `to_store`, two
    stores of one collection, with its memory id, key, every memory version and every
    record, the record keys of `set_keys` set (`WIDENED` for a widening). The target is
    written whole first, then the source purged, under the decision's review lease; a
    repeat runs the steps left."""
    until = time.monotonic() + PURGE_WAIT_S
    done = await _move_keys(
        org, [memory_key], from_store=from_store, to_store=to_store, set_keys=set_keys, until=until
    )
    return Moved(memory_key, done[memory_key])


async def widen(org: str, *, mirror: str, collection: str, source_name: str) -> Widened:
    """A source of `collection` whose per-item copies lived in its `mirror` is now read by
    the whole collection: its unreviewed decisions there retire, the others move into the
    collection (`move`, `MOVES_A_PURGE` at a time), a move an earlier call left with no
    row at the mirror is purged there, and a copy an earlier move left of a decision that
    stays in the mirror is removed, as the sync worker. A repeat finishes what an earlier
    call left; what is not started within `WIDEN_BUDGET_S` is left `later`. Nothing
    before every live server reads a scoped decision key (`decision_gates.scope_ready`),
    when no decision is mined into a mirror."""
    out = Widened()
    if not await decision_gates.scope_ready():
        return out
    until = time.monotonic() + WIDEN_BUDGET_S
    with acting_as(SYNC_WORKER_ACTOR):
        keys = await _source_keys(org, mirror, source_name)
        judged = await _judge(org, mirror, source_name, keys)
        unjudged = [k for k in keys if k not in judged]
        present = await _heads(org, mirror, unjudged)
        await _remove_strays(
            org,
            [k for k in keys if (k in judged and not judged[k].frozen) or k in present],
            from_store=mirror,
            to_store=collection,
        )
        out.retired, others = await _retire_judged(org, mirror, source_name, judged, until=until)
        out.left = {k: why for k, why in others.items() if why != "kept"}
        gone = [k for k in unjudged if k not in present]
        residue: set[str] = set()
        if gone:
            with decision_reads(), own_write_reads():
                residue = await store.copied_keys(
                    org, gone, from_namespace=mirror, to_namespace=collection
                )
        keep = sorted({k for k, why in others.items() if why == "kept"} | residue)
        if not keep:
            return out
        from server.memory.app.kind_records import ensure_kind_schema

        await ensure_kind_schema(org, collection, KINDS[SCHEMA_NAME])
        for start in range(0, len(keep), MOVES_A_PURGE):
            chunk = keep[start : start + MOVES_A_PURGE]
            if time.monotonic() >= until:
                out.left |= dict.fromkeys(chunk, "later")
                continue
            done = await _move_keys(
                org, chunk, from_store=mirror, to_store=collection, set_keys=WIDENED, until=until
            )
            out.moved += [k for k in chunk if not done[k]]
            out.left |= {k: why for k, why in done.items() if why}
    return out


__all__ = [
    "LEASE_WAIT_S",
    "MOVES_AT_ONCE",
    "MOVES_A_PURGE",
    "MOVE_TABLES",
    "PURGE_WAIT_S",
    "WIDENED",
    "WIDEN_BUDGET_S",
    "MoveClass",
    "MoveCounts",
    "Moved",
    "Widened",
    "dry_run",
    "move",
    "widen",
]
