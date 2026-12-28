"""Mined decisions moved between the two stores of their collection when a source's path
changes (docs/architecture/decision-lineage.md, Path changes).

A per-item source's decisions live in its collection's mirror; a collection-wide source's
in the collection. When a source switches from per-item to collection-wide, its
unreviewed decisions retire (`retire_unreviewed`), and the new scope mines them again from
the copies the switch sends, while a decision a person stood behind moves into the
collection with its memory id, key and history (`move`). The dry run of the switch counts
both from lineage (`dry_run`). Only a decision every live or kept edge of which comes from
the source's documents is counted, retired or moved: one another source also supports
stays where it is.

A move writes the target first and deletes the source last. It is refused while the
target holds another decision at the key or the target's blacklist refuses the decision's
active record. Under the decision's review lease it writes its records
(`records.copy_records`), every memory version through the authority's own insert, its
search documents and chunks through theirs, its proposals, then the rows no other writer
owns, each counted against the source's, and, last, its edges
(`server/memory/store/decision_moves.py`), and leaves a hash-only `decision.version` audit
row (action `moved`). The lineage link set is then sent under the decision's new owner,
with the scope links it held, and only a key whose set was sent goes through the decision
purge, which removes every row of the key in the source namespace and erases the links the
old owner held. `MOVE_TABLES` says what becomes of each table the purge deletes from. A
repeat finds the copy landed by the target's edges under the decision's memory id and runs
only the steps left, so a move stopped between its copies and its purge completes with no
duplicate; a widening repeated also purges a move whose source rows are already gone.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import Any, Final, Literal

from fastapi import HTTPException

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
# not a setting: how long a move waits for the source side's purge to be confirmed (its
# mutations are never awaited); a key past it is named as left
PURGE_WAIT_S: Final = 30.0
# not a setting: the decisions retired or copied at once
MOVES_AT_ONCE: Final = 8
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
    none of it, else why it stopped (`busy`, `refused`, `gone`, `purging`, `failed`)."""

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


def _key(namespace: str, memory_key: str) -> MemoryKey:
    return (namespace, *EXTRACTOR_WRITER, memory_key)


def _of_source(edge: LineageEdge, namespace: str, source_name: str) -> bool:
    return edge.doc_namespace == namespace and edge.source_name == source_name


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
    if not keys:
        return {}
    wanted = {k: _key(namespace, k) for k in keys}
    with decision_reads(), own_write_reads():
        heads = await memory_rows_by_identity_keys(
            [(org, *m) for m in wanted.values()], sequential=True, include_tombstoned=False
        )
        edges = await decision_sources.edges_of_decisions(org, list(wanted.values()))
    standing: dict[str, tuple[MemoryRow, list[LineageEdge]]] = {}
    for k, m in wanted.items():
        row = heads.get((org, *m))
        if row is None or not served(row):
            continue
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


async def _judged(org: str, namespace: str, source_name: str) -> dict[str, _Judged]:
    """The decisions of `namespace` mined from `source_name`'s documents there (`_judge`)."""
    keys = await _source_keys(org, namespace, source_name)
    return await _judge(org, namespace, source_name, keys)


async def dry_run(org: str, namespace: str, source_name: str) -> MoveCounts:
    """What a switch of the path of the source `source_name`, whose documents live in
    `namespace`, does with the decisions mined from them, counted from their live and
    kept edges from those documents, the rule `retire_unreviewed` and a move judge by:
    `move` those a person confirmed, pinned or edited (or whose author was not read),
    `retire` the others. A count of this moment: mining changes it."""
    judged = await _judged(org, namespace, source_name)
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
            head = await _head(org, namespace, memory_key)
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
    org: str, namespace: str, source_name: str, judged: Mapping[str, _Judged]
) -> tuple[list[str], dict[str, str]]:
    """Retire the unreviewed of `judged` (`_retire`): the keys retired, and every other
    judged decision with what it is, `kept` (a person stands behind it: it moves) or
    `left`."""
    unreviewed = sorted(k for k, j in judged.items() if not j.frozen)
    got = await bounded_gather(
        MOVES_AT_ONCE,
        (_retire(org, namespace, source_name, k, str(judged[k].row.memory_id)) for k in unreviewed),
        return_exceptions=True,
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


async def retire_unreviewed(
    org: str, namespace: str, source_name: str
) -> tuple[list[str], dict[str, str]]:
    """Retire the unreviewed decisions of `namespace` mined from `source_name`'s documents
    there (`_retire`). The keys retired, and every other decision of the source's
    documents with what it is: `kept` (a person stands behind it: it moves) or `left`."""
    judged = await _judged(org, namespace, source_name)
    return await _retire_judged(org, namespace, source_name, judged)


async def _head(org: str, namespace: str, memory_key: str) -> MemoryRow | None:
    """The extractor's newest row of the key, a tombstone too."""
    ident = (org, *_key(namespace, memory_key))
    with decision_reads(), own_write_reads():
        rows = await memory_rows_by_identity_keys([ident], sequential=True, include_tombstoned=True)
    return rows.get(ident)


async def _residue(
    org: str, memory_keys: Collection[str], *, from_store: str, to_store: str
) -> set[str]:
    """The keys of `memory_keys` with no row left at the source whose copy landed at the
    target: moves whose purge was not confirmed, which only their purge finishes."""
    if not memory_keys:
        return set()
    idents = [(org, *_key(from_store, k)) for k in memory_keys]
    with decision_reads(), own_write_reads():
        heads = await memory_rows_by_identity_keys(idents, sequential=True, include_tombstoned=True)
        return await store.copied_keys(
            org,
            [i[5] for i in idents if i not in heads],
            from_namespace=from_store,
            to_namespace=to_store,
        )


async def _copy_versions(org: str, memory_key: str, *, from_store: str, to_store: str) -> set[str]:
    """Every memory version of the key the target lacks, oldest first, one insert each
    through the authority's own path with its memory id, key and version kept; the
    memory ids the key's versions held."""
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
    for row in own:
        if int(row.version) not in there:
            await insert_memory_versions([build_memory_version_row(row, namespace=to_store)])
    return {str(r.memory_id) for r in own}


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
                "record_json": json.dumps(
                    records.restamped_record(r["record_json"], set_keys),
                    sort_keys=True,
                    default=str,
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
    memory_key: str,
    memory_id: str,
    *,
    from_store: str,
    to_store: str,
    set_keys: Mapping[str, Any],
) -> None:
    """Steps one to three of a move, under the decision's review lease: its records, every
    memory version, its search documents, its proposals, the keyed rows and, last, its
    edges; then its hash-only audit row, which names the key, the memory ids and how many
    records were copied."""
    async with review_lease(org, memory_id):
        copied = await records.copy_records(
            org, memory_key, from_namespace=from_store, to_namespace=to_store, set_keys=set_keys
        )
        ids = await _copy_versions(org, memory_key, from_store=from_store, to_store=to_store)
        await _copy_search(org, memory_key, from_store=from_store, to_store=to_store)
        await _copy_proposals(
            org, memory_key, from_store=from_store, to_store=to_store, set_keys=set_keys
        )
        await _copy_keyed(
            org,
            memory_key,
            ids,
            from_store=from_store,
            to_store=to_store,
            scope=str(set_keys.get("scope") or ""),
        )
    await decision_current.audit_version(
        org,
        to_store,
        {
            "memory_key": memory_key,
            "action": "moved",
            "from_namespace": from_store,
            "memory_ids": sorted(ids),
            "records_copied": copied,
        },
    )


async def _copy(
    org: str,
    memory_key: str,
    *,
    from_store: str,
    to_store: str,
    set_keys: Mapping[str, Any],
) -> tuple[str, list[ScopeLink]]:
    """The target written whole (`_write_target`), unless its copy already landed. '' with
    the scope links the decision holds at the source, or why nothing was copied: `refused`
    when the target holds another decision at the key or its blacklist refuses this one,
    `gone` for a key with no row at the source and no copy at the target."""
    head = await _head(org, from_store, memory_key)
    if head is not None:
        there = await _head(org, to_store, memory_key)
        if there is not None and str(there.memory_id) != str(head.memory_id):
            return "refused", []
    with decision_reads(), own_write_reads():
        landed = await store.copied_keys(
            org, [memory_key], from_namespace=from_store, to_namespace=to_store
        )
    if memory_key in landed:
        return "", await decision_lineage_links.scope_links(org, from_store, memory_key)
    if head is None:
        return "gone", []
    if await _blacklisted(org, memory_key, from_store=from_store, to_store=to_store):
        return "refused", []
    links = await decision_lineage_links.scope_links(org, from_store, memory_key)
    await _write_target(
        org,
        memory_key,
        str(head.memory_id),
        from_store=from_store,
        to_store=to_store,
        set_keys=set_keys,
    )
    return "", links


async def _copied(
    org: str,
    memory_key: str,
    *,
    from_store: str,
    to_store: str,
    set_keys: Mapping[str, Any],
) -> tuple[str, list[ScopeLink]]:
    """`_copy`, with its failure named: `busy` (a lease or a pending send), `refused`
    (the target holds another decision at the key, or its blacklist refuses this one),
    `gone` or `failed` (a copy written short included)."""
    try:
        return await _copy(
            org, memory_key, from_store=from_store, to_store=to_store, set_keys=set_keys
        )
    except OverloadedError:
        return "busy", []
    except records.CopyRefused:
        return "refused", []
    except Exception as e:  # noqa: BLE001 — one decision's move must not stop the others
        log.warning("decision %s/%s not copied: %s", from_store, memory_key, e)
        return "failed", []


async def _link(org: str, to_store: str, memory_key: str, links: list[ScopeLink]) -> bool:
    """The decision's lineage link set sent under its new owner, with the scope links it
    held; whether it was sent. The purge erases the old owner's links, the one place the
    scope links are kept, so a key whose set was not sent is not purged."""
    try:
        return await decision_lineage_links.assert_set(org, to_store, memory_key, add=links)
    except Exception as e:  # noqa: BLE001 — one decision's links must not stop the others
        log.warning("decision %s/%s: lineage links not sent: %s", to_store, memory_key, e)
        return False


async def _purge(org: str, from_store: str, keys: list[str]) -> set[str]:
    """The source side of the moves of `keys`: the decision purge of each in `from_store`,
    called again while some are not yet confirmed (its mutations are never awaited), up to
    PURGE_WAIT_S. The keys confirmed."""
    left = [_key(from_store, k) for k in keys]
    confirmed: set[str] = set()
    deadline = time.monotonic() + PURGE_WAIT_S
    delay = 0.5
    while left:
        done = await decision_purge.purge_keys(
            org,
            left,
            identity=purge_store.EXTRACTOR,
            lineage=True,
            cause="moved",
            pass_id=_PASS,
            vectors="now",
        )
        confirmed |= {k[4] for k in done}
        left = [k for k in left if k[4] not in confirmed]
        if not left or time.monotonic() + delay > deadline:
            break
        await asyncio.sleep(delay)
        delay = min(delay * 2, 4.0)
    return confirmed


async def _finish(
    org: str,
    copied: Mapping[str, list[ScopeLink]],
    *,
    from_store: str,
    to_store: str,
) -> dict[str, str]:
    """Steps four and five of the moves of `copied` (key -> the scope links each held):
    the lineage link sets sent under the new owner, then the source side of each key
    whose set was sent purged. key -> '' for a move done, `busy` for one whose set was not
    sent, `purging` for one whose purge was not confirmed in time."""
    keys = sorted(copied)
    sent = await bounded_gather(MOVES_AT_ONCE, (_link(org, to_store, k, copied[k]) for k in keys))
    linked = [k for k, ok in zip(keys, sent, strict=True) if ok]
    confirmed = await _purge(org, from_store, linked) if linked else set()
    return {k: "" if k in confirmed else "purging" if k in linked else "busy" for k in keys}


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
    written whole first (`_copy`), then the source purged; a repeat runs the steps left."""
    left, links = await _copied(
        org, memory_key, from_store=from_store, to_store=to_store, set_keys=set_keys
    )
    if left:
        return Moved(memory_key, left)
    done = await _finish(org, {memory_key: links}, from_store=from_store, to_store=to_store)
    return Moved(memory_key, done[memory_key])


async def widen(org: str, *, mirror: str, collection: str, source_name: str) -> Widened:
    """A source of `collection` whose per-item copies lived in its `mirror` is now read by
    the whole collection: its unreviewed decisions there retire (`retire_unreviewed`), the
    others move into the collection (`move`), and a move an earlier call left with no row
    at the mirror is purged there, as the sync worker. A repeat finishes what an earlier
    call left. Nothing before every live server reads a scoped decision key
    (`decision_gates.scope_ready`), when no decision is mined into a mirror."""
    out = Widened()
    if not await decision_gates.scope_ready():
        return out
    with acting_as(SYNC_WORKER_ACTOR):
        keys = await _source_keys(org, mirror, source_name)
        judged = await _judge(org, mirror, source_name, keys)
        out.retired, others = await _retire_judged(org, mirror, source_name, judged)
        out.left = {k: why for k, why in others.items() if why != "kept"}
        residue = await _residue(
            org, [k for k in keys if k not in judged], from_store=mirror, to_store=collection
        )
        keep = sorted({k for k, why in others.items() if why == "kept"} | residue)
        if not keep:
            return out
        from server.memory.app.kind_records import ensure_kind_schema

        await ensure_kind_schema(org, collection, KINDS[SCHEMA_NAME])
        got = await bounded_gather(
            MOVES_AT_ONCE,
            (
                _copied(org, k, from_store=mirror, to_store=collection, set_keys=WIDENED)
                for k in keep
            ),
        )
        copied = {k: links for k, (left, links) in zip(keep, got, strict=True) if not left}
        out.left |= {k: left for k, (left, _) in zip(keep, got, strict=True) if left}
        finished = await _finish(org, copied, from_store=mirror, to_store=collection)
    out.moved = sorted(k for k, left in finished.items() if not left)
    out.left |= {k: left for k, left in finished.items() if left}
    return out


__all__ = [
    "MOVES_AT_ONCE",
    "MOVE_TABLES",
    "PURGE_WAIT_S",
    "WIDENED",
    "MoveClass",
    "MoveCounts",
    "Moved",
    "Widened",
    "dry_run",
    "move",
    "retire_unreviewed",
    "widen",
]
