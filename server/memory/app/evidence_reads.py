"""memory.evidence and memory.provenance: the sources a memory rests on, and
how each entered memory."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Final

from server.core import audit_label, label_scope, pg, request_work
from server.core.ch import decision_reads, sequential_reads
from server.core.hashing import hash_text
from server.core.ifc import copied_class
from server.identity.app.request_scope import request_scope
from server.identity.app.restricted_access import reads_named_namespace
from server.identity.domain.read_scope import ReadFilters, scope_and
from server.knowledge.app import thread_heads
from server.knowledge.app.conversations import readable_threads
from server.memory.api.models_lifecycle import (
    MemoryEvidenceInput,
    MemoryEvidenceItem,
    MemoryEvidenceOutput,
    MemoryProvenanceInput,
    MemoryProvenanceLink,
    MemoryProvenanceOutput,
)
from server.memory.app import evidence_turns
from server.memory.app.decision_trust import apply_page_trust
from server.memory.app.filled_pages import filled
from server.memory.app.link_ends import judged_ends
from server.memory.app.provenance import writer_actor
from server.memory.app.search.named_memories import (
    MemoryTerm,
    fill_terms,
    latest_links_sql,
    memories_sql,
    rows_term,
)
from server.memory.domain.delete_marks import trace_body
from server.memory.domain.provenance import classify_trace, fenced_class
from server.memory.domain.search_types import RowKey, record_row_key, row_key_of
from server.memory.store import operator_edges, pg_memory
from server.memory.store.reads import WILDCARD_KEY_ORDER
from server.observability import audit as _audit
from server.observability import degradations
from server.observability.budget_shape import note_budget_shape

log = logging.getLogger(__name__)

# What `memory.provenance` calls each kind of source; an `app` trace and one of no
# convention are labelled from their own text.
_SOURCE_LABELS = {
    "manual": "Added manually",
    "conversation": "From a conversation",
    "learning": "From a reviewed learning",
    "run": "From a run",
    "contrast": "From two sessions compared",
    "document": "From an imported document",
    "extracted": "Extracted from messages",
    "observed": "Captured from tool activity",
    "consolidated": "Consolidated from other memories",
}


def _source_label(kind: str, source_trace: str, refs: tuple[str, ...]) -> str:
    """The words for a source of `kind` stated by `source_trace`, which names `refs`. An
    `app` trace and a `memory` one are labelled from the writer's text, which the answer
    serves as written too."""
    trace = source_trace.strip()
    if kind == "app":
        scheme, _, rest = trace.partition("://")
        return f"{scheme} · {rest}" if rest else scheme
    if kind == "memory":
        namespace, _, key = (refs[0] if refs else "").partition("/")
        return f"From {namespace} · {key}" if key else "From a memory of another namespace"
    return _SOURCE_LABELS.get(kind, trace)


async def _copy_source(
    org: str, namespace: str, memory_id: str, scope: ReadFilters
) -> tuple[bool, str]:
    """Whether the answer may name `namespace`, the one a copy came from, and the key of
    its memory `memory_id` while that is live there. Only a reader of `namespace` is told
    its name: a restricted namespace is answered to anyone else as a name that does not
    exist. A failed read names nothing, and `degraded` says so."""
    import server.memory.store as memory_repo

    if not (namespace and memory_id):
        return False, ""
    try:
        if not await reads_named_namespace(
            org, namespace, op="memory.provenance", transport="provenance"
        ):
            return False, ""
        source = await memory_repo.get_by_id(
            memory_id, scope=scope, org=org, namespace=namespace, fresh=True
        )
    except Exception as e:  # noqa: BLE001 — a copy's source is a hint; the rest of the answer is served
        log.warning("memory.provenance: copy source unread: %s: %s", type(e).__name__, e)
        degradations.partial("memory.provenance", "copied_unread", e)
        return False, ""
    return True, source.memory_key if source is not None else ""


_EVIDENCE_SCOPE_BY_SUPPORT = {
    "extracted_from": "cited",
    "lexical_support": "lexical",
    "window": "window",
    # consolidation lineage: evidence_id is a SOURCE MEMORY id
    "derived_from": "derived",
}


def evidence_scope(support_type: str, char_start: int, char_end: int, n_links: int) -> str:
    """Scope a belief-source link implies.

    `extracted_from` is a citation only when it carries a span or the memory has few links;
    older rows linked the whole window under `extracted_from` with zero-length spans, and
    those must read as `window` or an integrity measure counts them as citations."""
    scope = _EVIDENCE_SCOPE_BY_SUPPORT.get(support_type or "", "other")
    if scope == "cited" and char_end <= char_start and n_links > 3:
        return "window"
    return scope


# The columns of a link `memory.evidence` reads, and the links of the asked key under each
# name a row of it can be stored in.
_LINK_COLUMNS = (
    "namespace, memory_key, evidence_id, memory_id, support_type, char_start, char_end,"
    " created_at, tombstoned_at IS NOT NULL AS tombstoned"
)
_LINKS_OF_KEY = (
    "org = {org:String} AND namespace IN {linked:Array(String)} AND memory_key = {k:String}"
)


async def _belief_links(
    ch: Any, input: MemoryEvidenceInput, memory_id: str, row: RowKey, scope: ReadFilters
) -> list[dict[str, Any]]:
    """The belief-source links of `memory_id`, the row `row` the read resolved, stored in
    `row.namespace`, under that namespace (a labelled row's derived shadow) and under its
    target, where a consolidation links a summary's sources. Not FINAL: the inner query is
    the merge (`named_memories.latest_links_sql`), the latest row of each name and turn of
    the key, which another user's row can share. The read then keeps the live links whose
    latest row names `memory_id`, a turn linked under both names once, with its latest
    span, while the newest version of the row's identity and key there holds `memory_id`
    and the request's label condition and read scope admit it (`memories_sql`), read in the
    same statement, as the deep pass judges a hit's row, at sequential consistency with the
    decision settings (`apart_turns.retire_links`; docs/architecture/labels.md)."""
    params: dict[str, Any] = {
        "org": input.org,
        "linked": sorted({row.namespace, input.namespace}),
        "k": input.memory_key,
        "mid": memory_id,
        "ns": row.namespace,
    }
    term = rows_term([(row.agent, row.user_id, row.session_id, row.memory_key)], params)
    labels = await request_work.scope_and_withhold(input.org, [input.namespace])
    sql = fill_terms(_links_sql(term, scope_and(scope, params)), labels, params)
    with sequential_reads(), decision_reads():
        links: list[dict[str, Any]] = await ch.query_all(sql, params)
    return links


def _links_sql(term: MemoryTerm, in_scope: str) -> str:
    """The statement of `_belief_links`: the live links of the memory id `mid` under the
    names `linked`, while that id is the newest of `term`'s memory in the namespace `ns`
    and the label condition `fill_terms` fills admits it inside `in_scope`."""
    served = memories_sql([term], f"{in_scope} AND namespace = {{ns:String}}")
    return (
        "SELECT toString(evidence_id) AS eid, argMax(support_type, created_at) AS support_type, "
        "argMax(char_start, created_at) AS char_start, argMax(char_end, created_at) AS char_end, "
        "min(created_at) AS first_seen "
        f"FROM ({latest_links_sql(_LINK_COLUMNS, _LINKS_OF_KEY)}) "
        "WHERE memory_id = {mid:UUID} AND NOT tombstoned "
        f"AND memory_id IN (SELECT mid FROM ({served})) "
        "GROUP BY evidence_id "
        "ORDER BY first_seen, evidence_id LIMIT 1000"
    )


# Its own function, so handle_memory_evidence stays under the function-length gate.
async def _audit_sensitive_read(input: MemoryEvidenceInput, memory_id: str, row: Any) -> None:
    """The `memory.sensitive_read` audit row of `row`, the memory read, with its label:
    noted as the "audited" budget shape."""
    note_budget_shape("audited")
    await _audit.emit(
        "memory.sensitive_read",
        org=input.org,
        namespace=input.namespace,
        actor=writer_actor(input.agent),
        subject={
            "memory_key": input.memory_key,
            "memory_id": memory_id,
            **audit_label.subject_field(row),
        },
    )


async def _key_head(
    ch: Any, input: MemoryEvidenceInput, scope: ReadFilters
) -> dict[str, Any] | None:
    """The live row of the key under a concrete agent with a `*` user or session, as
    memory.list accepts: every axis but a `*` one, '-' matched as written. Extracted
    memories carry the extraction's session_id, which a caller auditing a namespace does
    not know. Still inside the read scope and the namespace's label scope. Several
    identities may hold the key: the row a key read with an open axis serves answers
    (`WILDCARD_KEY_ORDER`). Not `memory_repo.get_many_by_keys`: its non-strong read leaves
    out a `high` row past its retention window, which memory.evidence serves until the
    sweep as its exact read does, and its strong read marks a read that feeds a write and
    on ClickHouse costs a sequentially consistent locate and a second fetch.

    Under the Postgres authority the head is the authority's, as the exact read takes it
    there, read with the same axes open and no requested version
    (`pg_memory.heads_for_identity`): ClickHouse may not hold a write committed there yet,
    and would answer with the version before it, a deleted memory included, and serve a
    caller that a revision's label leaves out the older version and the turns its id
    links. A failed read fails the call, as a failed exact read does."""
    if pg.enabled():
        heads = await pg_memory.heads_for_identity(
            (input.org, input.namespace, input.agent, input.user_id, input.session_id),
            [input.memory_key],
            scope=scope,
            requested=False,
        )
        return heads.get(input.memory_key)
    params: dict[str, Any] = {"o": input.org, "k": input.memory_key}
    # On `loom.memory`'s rules, with no requested version, as the authority's read takes them.
    in_label = await label_scope.where(
        params, org=input.org, targets=[input.namespace], table="loom.memory", requested=False
    )
    axes = ""
    for column, value in (
        ("agent", input.agent),
        ("user_id", input.user_id),
        ("session_id", input.session_id),
    ):
        if value != "*":
            axes += f" AND {column} = {{{column}:String}}"
            params[column] = value
    hit = await ch.query_all(
        "SELECT memory_id, namespace, value, sensitivity, content_sha256, "
        "memory_type, agent, user_id, session_id, source_resource_id, source_class, "
        "input_namespaces, label_set_id, reach_removed FROM loom.memory FINAL "
        f"WHERE org = {{o:String}} AND {in_label} AND memory_key = {{k:String}} "
        "AND tombstoned_at IS NULL"
        + axes
        + scope_and(scope, params)
        + f" ORDER BY {WILDCARD_KEY_ORDER} LIMIT 1",
        params,
    )
    if not hit:
        return None
    # Its org, key and content hash identify it to the audit rows that name it
    # (`audit_label.note`).
    return {
        **hit[0],
        "memory_id": str(hit[0]["memory_id"]),
        "content_sha256": hash_text(hit[0]["content_sha256"]),
        "org": input.org,
        "memory_key": input.memory_key,
    }


async def _source_heads(
    ch: Any, input: MemoryEvidenceInput, src_ids: list[str], scope: ReadFilters
) -> list[dict[str, Any]]:
    """The newest live row of each source memory of `src_ids` under the namespace or its
    derived shadow, inside the read scope and the label scope with no requested version,
    whatever its expiry, the deleted and `high` rows left out before the pick: a cited
    memory that is `high` is readable by key alone. An id held under both names, or at
    two keys, answers with its newer row, the target's at one version. Each carries its
    org, id, key, name and label columns, which identify it to the audit rows that name it
    (`audit_label.note`). ClickHouse's read selects no content hash: no audit row of the
    call names a source's, and under FINAL the read would fetch the hash of every row of
    the namespace it merges.

    Under the Postgres authority they are the authority's heads
    (`pg_memory.source_heads_by_ids`): ClickHouse may still hold a source the authority
    deleted, or one a revision there marked `high`, until it catches up. A failed read fails
    the call, as a failed head read does."""
    if pg.enabled():
        return await pg_memory.source_heads_by_ids(input.org, input.namespace, src_ids, scope=scope)
    src_params: dict[str, Any] = {"o": input.org, "ids": src_ids}
    in_label = await label_scope.where(
        src_params, org=input.org, targets=[input.namespace], table="loom.memory", requested=False
    )
    rows = await ch.query_all(
        "SELECT memory_id, namespace, memory_key, value, created_at, source_class, "
        "input_namespaces, label_set_id, reach_removed "
        f"FROM loom.memory FINAL WHERE org = {{o:String}} AND {in_label} "
        "AND memory_id IN {ids:Array(UUID)} AND tombstoned_at IS NULL "
        "AND sensitivity != 'high'"
        + scope_and(scope, src_params)
        + " ORDER BY version DESC, namespace LIMIT 1 BY memory_id",
        src_params,
    )
    return [{**r, "memory_id": str(r["memory_id"]), "org": input.org} for r in rows]


async def _source_memories(
    ch: Any, input: MemoryEvidenceInput, src_ids: list[str], scope: ReadFilters
) -> dict[str, dict[str, Any]]:
    """The evidence of a derived row's links by id: a derived row (consolidation) cites the
    memories it compressed, and their text is what a drift audit of the derived row
    compares against, with each memory's class. A source the read does not serve answers
    as one with no row."""
    if not src_ids:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for head in await _source_heads(ch, input, src_ids, scope):
        # Noted for the call's audit rows, as a read by id notes the head it serves.
        audit_label.note(head)
        val = head.get("value")
        text = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
        out[head["memory_id"]] = {
            "role": "memory",
            "observed_at": head.get("created_at"),
            "content": f"[{head.get('memory_key', '')}] {text}",
            "source_class": copied_class(fenced_class(str(head.get("source_class") or ""))),
        }
    return out


async def handle_memory_evidence(input: MemoryEvidenceInput) -> MemoryEvidenceOutput:
    """The turns a memory was extracted from, with spans and link scope.

    No join under FINAL: the belief-source links for the key, the evidence rows
    they point at, then the live recorded turns of those rows' sessions.
    Identity-scoped like `memory.provenance`; a key outside the caller's
    namespace is `found=False`."""
    import server.memory.store as memory_repo
    from server.core.ch import get_client as _get_client

    identity = memory_repo.Identity(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
    )
    scope = request_scope()
    row = await memory_repo.get_by_key(identity, input.memory_key, fresh=True, scope=scope)
    ch = _get_client()
    memory_id = str(getattr(row, "memory_id", "") or "") if row is not None else ""
    # The row served, as it is stored (a derived shadow's included), and the row a decision's
    # trust fields are read from: the key's head, or its wildcard hit.
    served = record_row_key(row) if row is not None else None
    trust_row: Any = row
    value: Any = row.value if row is not None else None
    sensitivity = row.sensitivity if row is not None else ""
    source_class = row.source_class if row is not None else ""
    # Under the `*` agent, get_by_key already read the key with these axes.
    if row is None and input.agent != "*" and "*" in (input.session_id, input.user_id):
        hit = await _key_head(ch, input, scope)
        if hit is not None:
            # Noted for the call's audit rows, as a key read notes the head it serves.
            audit_label.note(hit)
            memory_id, value, trust_row = hit["memory_id"], hit.get("value"), hit
            served = row_key_of(input.namespace, hit)
            sensitivity = str(hit.get("sensitivity") or "")
            source_class = str(hit.get("source_class") or "")
    if served is None:
        return MemoryEvidenceOutput(found=False)
    links = await _belief_links(ch, input, memory_id, served, scope)
    n_links = len(links)
    counts = {"cited": 0, "lexical": 0, "window": 0, "derived": 0}
    scoped: list[tuple[dict[str, Any], str]] = []
    for link in links:
        sc = evidence_scope(
            str(link.get("support_type") or ""),
            int(link.get("char_start") or 0),
            int(link.get("char_end") or 0),
            n_links,
        )
        if sc in counts:
            counts[sc] += 1
        scoped.append((link, sc))
    page = scoped[: int(input.limit)]
    ids = [str(link["eid"]) for link, sc in page if sc != "derived"]
    src_ids = [str(link["eid"]) for link, sc in page if sc == "derived"]
    ev_by_id = await evidence_turns.evidence_rows(ch, input, ids, scope, served.namespace)
    ev_by_id.update(await _source_memories(ch, input, src_ids, scope))
    items: list[Any] = []
    for link, sc in page:
        ev = ev_by_id.get(str(link["eid"]), {})
        content = str(ev.get("content") or "")
        cs, ce = int(link.get("char_start") or 0), int(link.get("char_end") or 0)
        span = content[cs:ce] if 0 <= cs < ce <= len(content) else ""
        items.append(
            MemoryEvidenceItem(
                evidence_id=str(link["eid"]),
                support_type=str(link.get("support_type") or ""),
                scope=sc,  # type: ignore[arg-type]
                role=str(ev.get("role") or ""),
                observed_at=ev.get("observed_at"),
                content=content[:600],
                char_start=cs,
                char_end=ce,
                span=span,
                # A derived item's source memory's copied class; a turn names none.
                source_class=str(ev.get("source_class") or ""),
                **evidence_turns.item_fields(ev),
            )
        )
    items.sort(
        key=lambda it: (it.observed_at is None, it.observed_at or datetime.min, it.evidence_id)
    )
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    if sensitivity == "high":
        # A key read of a 'high' row is audited, as memory.get audits it,
        # once the answer is built.
        await _audit_sensitive_read(input, memory_id, trust_row)
    out = MemoryEvidenceOutput(
        found=True,
        memory_key=input.memory_key,
        memory_id=memory_id,
        value=text[:2000],
        source_class=copied_class(fenced_class(source_class)),
        items=items,
        truncated=n_links > len(page),
        cited=counts["cited"],
        lexical=counts["lexical"],
        window=counts["window"],
        derived=counts["derived"],
    )
    if trust_row is not None:
        # The value is served, a `high` row's under the audit row above, so its people
        # and check flags are too.
        await apply_page_trust(input.org, [(out, trust_row)], serves_high_value=True)
    return out


async def _live_thread(
    input: MemoryProvenanceInput, thread_id: str, scope: ReadFilters
) -> tuple[bool, str]:
    """Whether the source conversation is live for the caller, and its title. A deleted or
    erased conversation is not retained, and one outside the caller's read scope or session
    reach is not the caller's to open: neither makes the link live nor hands back the
    title. A failed directory or thread read makes no link live either, and `degraded`
    names it."""
    from server.core.ch import get_client as _get_client

    if not thread_id:
        return False, ""
    try:
        if not await readable_threads(input.org, input.namespace, [thread_id], scope):
            return False, ""
        if pg.enabled():
            return True, await thread_heads.head_title(input.org, input.namespace, thread_id)
        params: dict[str, Any] = {"o": input.org, "t": thread_id}
        # A title carries the removals of the turns it was written from.
        names = await label_scope.where(params, org=input.org, targets=[input.namespace])
        tt = await _get_client().query_one(
            "SELECT title FROM loom.conversation_threads FINAL "
            f"WHERE org = {{o:String}} AND {names} "
            "AND thread_id = {t:String} AND tombstoned_at IS NULL LIMIT 1",
            params,
        )
    except Exception as e:  # noqa: BLE001 — a thread link is a hint; the rest of the answer is served
        log.warning("memory.provenance: thread unread: %s: %s", type(e).__name__, e)
        degradations.partial("memory.provenance", "thread_unread", e)
        return False, ""
    return True, (tt or {}).get("title", "") or ""


# not a setting: the authored links memory.provenance lists, newest first
PROVENANCE_LINKS: Final = 50


def _other_end(row: Mapping[str, Any], key: str) -> str:
    """The key at the other end of a link row touching `key`."""
    return str((row.get("to_key") if row.get("from_key") == key else row.get("from_key")) or "")


def _link_row_at(row: Mapping[str, Any]) -> tuple[str, str, str, str, str]:
    """A link row's place in the provenance list, the cursor `operator_edges.touching_rows`
    reads past."""
    return (
        str(row["written_at"]),
        str(row["from_key"]),
        str(row["to_key"]),
        str(row["relation"]),
        str(row["author"]),
    )


async def _served_links(
    org: str, namespace: str, key: str, scope: ReadFilters
) -> list[dict[str, Any]]:
    """The newest `PROVENANCE_LINKS` authored links (`memory.link`) touching `key`, both
    ways, that the request is served. The link table is read by namespace name alone, so a
    link is listed only beside the item at its other end (`link_ends.judged_ends`): not at
    a key the request's label scope hides, nor at a session digest key no live row holds
    whose session's digest it is not served, as `memory.backlinks` lists one. A request
    bound below the namespace, which `memory.backlinks` refuses, is listed only the links
    whose other end a live row inside its read `scope` holds, or a digest it is served
    there. The list reads on past the links it leaves out (`filled_pages.filled`): its
    length says nothing of them."""

    async def read(after: tuple[str, str, str, str, str] | None, size: int) -> list[dict[str, Any]]:
        return await operator_edges.touching_rows(org, namespace, key, limit=size, after=after)

    async def served(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        ends = await judged_ends(org, namespace, {_other_end(r, key) for r in rows}, scope=scope)
        return [r for r in rows if _other_end(r, key) not in ends.unserved]

    listed, _ = await filled(
        read, served, _link_row_at, None, PROVENANCE_LINKS, op="memory.provenance"
    )
    return listed


async def _listed_links(
    org: str, namespace: str, key: str, scope: ReadFilters
) -> list[dict[str, Any]]:
    """`_served_links`, or none when they cannot all be judged, past a scan budget among
    them, which `degraded` names as `links_unread`: a link is never served unjudged."""
    try:
        return await _served_links(org, namespace, key, scope)
    except Exception as e:  # noqa: BLE001 — the links are a part of the answer; unjudged ones are left out, never served
        log.warning("memory.provenance: links unread: %s: %s", type(e).__name__, e)
        degradations.partial("memory.provenance", "links_unread", e)
        return []


async def handle_memory_provenance(
    input: MemoryProvenanceInput,
) -> MemoryProvenanceOutput:
    """Resolve where a memory came from, for user-facing provenance.

    Classifies the memory's source_trace and — for conversation-sourced memories
    — checks whether the source transcript is still retained (recording may be
    off per-namespace, or the conversation deleted), so the
    UI offers a live link only when it will actually resolve rather than
    dead-ending.
    """
    import server.memory.store as memory_repo

    identity = memory_repo.Identity(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
    )
    scope = request_scope()
    row = await memory_repo.get_by_key(identity, input.memory_key, fresh=True, scope=scope)
    if row is None:
        return MemoryProvenanceOutput(found=False)

    source_trace = trace_body(getattr(row, "source_trace", ""))
    source = classify_trace(source_trace)
    thread_id = source.refs[0] if source.kind == "conversation" and source.refs else ""
    copied_from = getattr(row, "cross_promoted_from_namespace", "") or ""
    copied_id = str(getattr(row, "cross_promoted_from_memory_id", "") or "")

    # The thread check, the copy's source and the edge read are independent: read side
    # by side.
    (thread_exists, thread_title), copy, edge_rows = await asyncio.gather(
        _live_thread(input, thread_id, scope),
        _copy_source(input.org, copied_from, copied_id, scope),
        _listed_links(input.org, input.namespace, input.memory_key, scope),
    )
    copy_named, copied_key = copy
    links = [
        MemoryProvenanceLink(
            direction="out" if r.get("from_key") == input.memory_key else "in",
            memory_key=_other_end(r, input.memory_key),
            relation=r.get("relation", "") or "",
            label=r.get("label", "") or "",
            explanation=r.get("explanation", "") or "",
            evidence=[str(e) for e in (r.get("evidence") or [])],
            # Float32 on disk: round so 0.9 reads back as 0.9, not 0.8999999761.
            confidence=(
                round(float(r["confidence"]), 4) if r.get("confidence") is not None else 1.0
            ),
            author=r.get("author", "") or "",
            run_id=r.get("run_id", "") or "",
        )
        for r in edge_rows
    ]

    return MemoryProvenanceOutput(
        found=True,
        source_resource_id=row.source_resource_id,
        links=links,
        source_trace=source_trace,
        source_kind=source.kind,
        source_label=_source_label(source.kind, source_trace, source.refs),
        thread_id=thread_id,
        thread_exists=thread_exists,
        thread_title=thread_title,
        agent=getattr(row, "agent", "") or "",
        session_id=getattr(row, "session_id", "") or "",
        run_id=getattr(row, "run_id", "") or "",
        written_at=str(getattr(row, "created_at", "") or ""),
        actor=getattr(row, "actor", "") or "",
        source_class=fenced_class(getattr(row, "source_class", "") or ""),
        copied_from_namespace=copied_from if copy_named else "",
        copied_from_memory_id=copied_id if copy_named else "",
        copied_from_key=copied_key,
    )
