"""Per-memory evidence state classification for skills and other memory-citing artefacts.

Follows consolidation merges via `id_liveness.resolve_live`, then classifies each resolved
head as `available`, `superseded`, `expired`, `set_aside`, `contradicted`,
`upstream_changed`, `out_of_date` (standing code links or merged/closed PR/issue events),
or `gone`. Runs with the server's own reach and authorizes nothing; callers must withhold
unreadable namespaces from responses.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import code_link_reads, code_state, event_ref_reads, id_liveness, upstream
from server.memory.domain import code_change, protection, record_kinds
from server.memory.domain.temporal_sql import SUPERSEDED_STATUS, past_end
from server.memory.store import reads as memory_reads
from server.memory.store import user_corrections as user_corrections_store
from server.memory.store.rows import MemoryRow, version_time

# Per-entry evidence states.
AVAILABLE = "available"
SUPERSEDED = "superseded"
EXPIRED = "expired"
SET_ASIDE = "set_aside"
CONTRADICTED = "contradicted"
UPSTREAM_CHANGED = "upstream_changed"
OUT_OF_DATE = "out_of_date"
GONE = "gone"


def _row_state(row: MemoryRow) -> str:
    """State determinable from the memory row itself; '' when external checks are needed."""
    if row.tombstoned_at is not None or row.status == "rejected" or row.redacted_at is not None:
        return GONE
    if row.status == SUPERSEDED_STATUS:
        return SUPERSEDED
    if row.status == "expired" or past_end(row.expires_at, row.valid_to):
        return EXPIRED
    if protection.set_aside(row) or record_kinds.state_value(row.memory_type, row.tags) in (
        "set_aside",
        "refuted",
    ):
        return SET_ASIDE
    if row.status == "conflicted":
        return CONTRADICTED
    return ""


async def _user_contradicted_ids(org: str, rows: Sequence[MemoryRow]) -> set[tuple[str, str]]:
    """`(namespace, memory_id)` of `rows` contradicted by two or more distinct users."""
    by_ns: dict[str, list[MemoryRow]] = defaultdict(list)
    for row in rows:
        by_ns[row.namespace].append(row)
    contradicted: set[tuple[str, str]] = set()
    for ns, ns_rows in by_ns.items():
        corrections = await user_corrections_store.contradicted(org, ns)
        if not corrections:
            continue
        authors: dict[tuple[str, str], dict[str, datetime]] = {}
        for r in corrections:
            said = (str(r["memory_key"]), str(r["memory_sha256"]))
            authors.setdefault(said, {})[str(r["author"])] = r["last_at"]
        for row in ns_rows:
            if row.content_sha256:
                if len(authors.get((row.memory_key, row.content_sha256), {})) >= 2:
                    contradicted.add((ns, str(row.memory_id)))
            else:
                written = version_time(int(row.version))
                who = {
                    author
                    for (k, _sha), by_author in authors.items()
                    if k == row.memory_key
                    for author, at in by_author.items()
                    if written <= at
                }
                if len(who) >= 2:
                    contradicted.add((ns, str(row.memory_id)))
    return contradicted


async def _upstream_changed_ids(org: str, rows: Sequence[MemoryRow]) -> set[tuple[str, str]]:
    """`(namespace, memory_id)` of `rows` whose upstream dependency has changed."""
    refs = [
        upstream.RowRef(row.namespace, row.agent, row.user_id, row.session_id, row.memory_key)
        for row in rows
    ]
    notes = await upstream.notes_for_rows(org, refs, scope=WHOLE_NAMESPACE, op="skill.evidence")
    return {
        (row.namespace, str(row.memory_id))
        for row, ref in zip(rows, refs, strict=True)
        if (note := notes.get(ref)) is not None and note.state == "changed"
    }


def _event_row_dict(row: MemoryRow) -> dict[str, Any]:
    """Row mapping carrying every column `guidance_event_flags` and `event_refs.marks` read,
    including `confirmed_at` and `verified_by` so `code_change.clear_times` clears marks on
    confirmed or verified revisions."""
    head = code_link_reads.head_of(row)
    head.update(
        {
            "memory_id": str(row.memory_id),
            "agent": row.agent,
            "session_id": row.session_id,
            "memory_key": row.memory_key,
            "content_sha256": row.content_sha256,
            "actor": row.actor,
            "source_class": row.source_class,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
            "version": row.version,
        }
    )
    return head


async def _out_of_date_ids(org: str, rows: Sequence[MemoryRow]) -> set[tuple[str, str]]:
    """Memories marked by a stale code link or a merged or closed PR or issue."""
    # Both readers index by id alone. A snapshot restored into another namespace
    # keeps its ids, so each copy needs a separate batch.
    copies: dict[str, int] = defaultdict(int)
    batches: dict[int, list[MemoryRow]] = defaultdict(list)
    for row in rows:
        mid = str(row.memory_id)
        batches[copies[mid]].append(row)
        copies[mid] += 1
    stale: set[tuple[str, str]] = set()
    for batch in batches.values():
        states, flags = await asyncio.gather(
            code_state.read_states("skill.evidence", org, batch),
            event_ref_reads.guidance_event_flags(org, [_event_row_dict(r) for r in batch]),
        )
        for row, flag in zip(batch, flags, strict=True):
            mid = str(row.memory_id)
            state = states.get(mid)
            if flag is not None or (state is not None and state.code_state in code_change.STALE):
                stale.add((row.namespace, mid))
    return stale


async def memory_states(
    org: str, pairs: Sequence[tuple[str, str]], *, strong: bool
) -> dict[tuple[str, str], str]:
    """Per-memory evidence state for each `(namespace, memory_id)`."""
    if not pairs:
        return {}
    resolved = await id_liveness.resolve_live(org, pairs, strong=strong)
    out: dict[tuple[str, str], str] = {}
    by_ns: dict[str, list[str]] = defaultdict(list)
    for pair, target in resolved.items():
        if target is None:
            out[pair] = GONE
        else:
            by_ns[target[0]].append(target[1])
    if not by_ns:
        return out
    loaded: dict[tuple[str, str], MemoryRow] = {}
    ns_list = sorted(by_ns)
    ns_heads = await asyncio.gather(
        *(
            memory_reads.heads_by_ids_for_write(org, ns, sorted(set(by_ns[ns])), strong=strong)
            for ns in ns_list
        )
    )
    for ns, heads in zip(ns_list, ns_heads, strict=True):
        for mid, row in heads.items():
            loaded[(ns, mid)] = row

    active_rows: dict[tuple[str, str], MemoryRow] = {}
    target_state: dict[tuple[str, str], str] = {}
    for target in {t for t in resolved.values() if t is not None}:
        loaded_row = loaded.get(target)
        if loaded_row is None:
            target_state[target] = GONE
            continue
        local = _row_state(loaded_row)
        if local:
            target_state[target] = local
        else:
            active_rows[target] = loaded_row

    if active_rows:
        rows_list = list(active_rows.values())
        contradicted, upstream_changed, out_of_date = await asyncio.gather(
            _user_contradicted_ids(org, rows_list),
            _upstream_changed_ids(org, rows_list),
            _out_of_date_ids(org, rows_list),
        )
        for target in active_rows:
            if target in contradicted:
                target_state[target] = CONTRADICTED
            elif target in upstream_changed:
                target_state[target] = UPSTREAM_CHANGED
            elif target in out_of_date:
                target_state[target] = OUT_OF_DATE
            else:
                target_state[target] = AVAILABLE

    for pair, target in resolved.items():
        if target is not None:
            out[pair] = target_state[target]
    return out
