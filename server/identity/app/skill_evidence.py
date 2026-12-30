"""The runs and memories a skill revision names as what it was built from.

An entry is a kind, a namespace and an id: no text, title or author of the row it names
is read or copied. A save checks that its caller can read every entry
(`unreadable_positions`); a publish checks that every entry still exists (`available`),
with the server's own reach. A read that asks for a revision's evidence answers the
entries its caller may read (`shown`), each with its current state (`states`).
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Collection, Sequence
from contextlib import nullcontext
from datetime import datetime
from typing import Any
from uuid import UUID

from server.core.ch import sequential_reads
from server.identity.api.models_skills import SkillEvidence, SkillEvidenceEntry, SkillNote
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.identity.domain.skill_decide import Entry
from server.memory.app import code_state, event_ref_reads, id_liveness, upstream
from server.memory.domain import code_change, protection, record_kinds
from server.memory.domain.temporal_sql import SUPERSEDED_STATUS, past_end
from server.memory.store import reads as memory_reads
from server.memory.store import user_corrections as user_corrections_store
from server.memory.store.rows import MemoryRow, version_time
from server.operations.base import Role
from server.tasks.app import run as runs

RUN = "run"
MEMORY = "memory"
UNREADABLE = "evidence_unreadable"

# Per-entry evidence states.
AVAILABLE = "available"
SUPERSEDED = "superseded"
EXPIRED = "expired"
SET_ASIDE = "set_aside"
CONTRADICTED = "contradicted"
UPSTREAM_CHANGED = "upstream_changed"
OUT_OF_DATE = "out_of_date"
GONE = "gone"


def _entry(sent: SkillEvidence) -> Entry | None:
    """The entry as it is stored: a memory's id in its canonical lower-case form, so two
    spellings of one id are one entry. None for a memory id that is no UUID."""
    if sent.kind != MEMORY:
        return sent.kind, sent.namespace, sent.id
    try:
        return sent.kind, sent.namespace, str(UUID(sent.id))
    except ValueError:
        return None


def normalized(entries: Sequence[SkillEvidence]) -> list[Entry]:
    """The entries as `(kind, namespace, id)`, in the order given, each once. An id that
    cannot be a memory's is left out: `unreadable_positions` refuses its save."""
    return list(dict.fromkeys(entry for sent in entries if (entry := _entry(sent)) is not None))


def stored(entries: Sequence[Entry]) -> list[dict[str, str]]:
    """The entries as a row's `origin` holds them."""
    return [{"kind": kind, "namespace": namespace, "id": id} for kind, namespace, id in entries]


async def available(org: str, entries: Sequence[Entry], *, strong: bool) -> dict[Entry, bool]:
    """For each entry, whether its row exists.

    A run exists while the run ledger holds a row of it. A memory exists as
    `id_liveness.live_or_merged` says: live, superseded or expired, or merged by a
    consolidation into a summary that is. One run statement and the bounded reads of
    `live_or_merged`, however many entries. A failed read raises: no entry is answered
    from one. It authorizes nothing. `strong`: read with sequential consistency."""
    run_pairs = {(namespace, id) for kind, namespace, id in entries if kind == RUN}
    memory_pairs = sorted({(namespace, id) for kind, namespace, id in entries if kind == MEMORY})
    with sequential_reads() if strong else nullcontext():
        held = await runs.existing_run_ids(org, run_pairs) if run_pairs else set()
        live = (
            await id_liveness.live_or_merged(org, memory_pairs, strong=strong)
            if memory_pairs
            else {}
        )
    return {
        (kind, namespace, id): (namespace, id) in held if kind == RUN else live[(namespace, id)]
        for kind, namespace, id in entries
    }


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


async def _code_stale_ids(org: str, rows: Sequence[MemoryRow]) -> set[tuple[str, str]]:
    """`(namespace, memory_id)` of `rows` whose standing code links are stale."""
    states_by_id = await code_state.read_states("skill.evidence", org, rows)
    return {
        (row.namespace, str(row.memory_id))
        for row in rows
        if (cstate := states_by_id.get(str(row.memory_id))) is not None
        and cstate.code_state in code_change.STALE
    }


def _event_row_dict(row: MemoryRow) -> dict[str, Any]:
    """Row mapping carrying every column `event_ref_reads.guidance_event_flags` reads."""
    return {
        "memory_id": str(row.memory_id),
        "mid": str(row.memory_id),
        "namespace": row.namespace,
        "agent": row.agent,
        "user_id": row.user_id,
        "session_id": row.session_id,
        "memory_key": row.memory_key,
        "tags": list(row.tags),
        "files": list(row.files),
        "content_sha256": row.content_sha256,
        "sha": row.content_sha256,
        "status": row.status,
        "actor": row.actor,
        "source_class": row.source_class,
        "verified_at": row.verified_at,
        "verified_sha256": row.verified_sha256,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
        "version": row.version,
    }


async def _event_out_of_date_ids(org: str, rows: Sequence[MemoryRow]) -> set[tuple[str, str]]:
    """`(namespace, memory_id)` of `rows` labelled out of date by a merged/closed PR or issue."""
    flags = await event_ref_reads.guidance_event_flags(org, [_event_row_dict(r) for r in rows])
    return {
        (row.namespace, str(row.memory_id))
        for row, flag in zip(rows, flags, strict=True)
        if flag is not None
    }


async def memory_states(
    org: str, pairs: Sequence[tuple[str, str]], *, strong: bool
) -> dict[tuple[str, str], str]:
    """Per-memory evidence state for each `(namespace, memory_id)`.

    Follows consolidation merges via `id_liveness.resolve_live`, then inspects the
    resolved head for `superseded`, `expired`, `set_aside`, `contradicted`,
    `upstream_changed`, and `out_of_date` (code links and PR/issue checks). Runs with
    the server's own reach and authorizes nothing; callers must withhold unreadable
    namespaces from responses.
    """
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
        row = loaded.get(target)
        if row is None:
            target_state[target] = GONE
            continue
        local = _row_state(row)
        if local:
            target_state[target] = local
        else:
            active_rows[target] = row

    if active_rows:
        rows_list = list(active_rows.values())
        contradicted, upstream_changed, code_stale, event_stale = await asyncio.gather(
            _user_contradicted_ids(org, rows_list),
            _upstream_changed_ids(org, rows_list),
            _code_stale_ids(org, rows_list),
            _event_out_of_date_ids(org, rows_list),
        )
        for target in active_rows:
            if target in contradicted:
                target_state[target] = CONTRADICTED
            elif target in upstream_changed:
                target_state[target] = UPSTREAM_CHANGED
            elif target in code_stale or target in event_stale:
                target_state[target] = OUT_OF_DATE
            else:
                target_state[target] = AVAILABLE

    for pair, target in resolved.items():
        if target is not None:
            out[pair] = target_state[target]
    return out


async def states(org: str, entries: Sequence[Entry], *, strong: bool) -> dict[Entry, str]:
    """For each entry, its current state (`available`, `superseded`, `expired`,
    `set_aside`, `contradicted`, `upstream_changed`, `out_of_date`, or `gone`)."""
    run_pairs = {(namespace, id) for kind, namespace, id in entries if kind == RUN}
    memory_pairs = sorted({(namespace, id) for kind, namespace, id in entries if kind == MEMORY})
    with sequential_reads() if strong else nullcontext():
        held = await runs.existing_run_ids(org, run_pairs) if run_pairs else set()
        mem = await memory_states(org, memory_pairs, strong=strong) if memory_pairs else {}
    return {
        (kind, namespace, id): (
            (AVAILABLE if (namespace, id) in held else GONE)
            if kind == RUN
            else mem[(namespace, id)]
        )
        for kind, namespace, id in entries
    }


async def shown(
    org: str, entries: Sequence[Entry], readable: Collection[str]
) -> list[SkillEvidenceEntry]:
    """The entries of a revision's stored list that are in the namespaces `readable`,
    each with its place in that list, counted from 1, whether its row exists
    (`available`), and its current per-entry `state`.

    `readable` is its caller's answer on who may read which namespace. State is read of
    the kept entries alone, with sequential consistency, as a publish reads it; a list
    that keeps none reads nothing. A failed read raises."""
    kept = [(at, entry) for at, entry in enumerate(entries, 1) if entry[1] in readable]
    if not kept:
        return []
    entry_states = await states(org, [entry for _, entry in kept], strong=True)
    return [
        SkillEvidenceEntry(
            position=at,
            kind=entry[0],
            namespace=entry[1],
            id=entry[2],
            available=entry_states[entry] != GONE,
            state=entry_states[entry],
        )
        for at, entry in kept
    ]


async def unreadable_positions(org: str, entries: Sequence[SkillEvidence]) -> list[int]:
    """The positions, counted from 1 in the list as sent, of every entry that names no
    row the caller can read: its namespace is not the caller's to read, its id cannot be
    a memory's, or the row does not exist.

    The role is asked once for each distinct namespace, and existence only of entries in
    namespaces the caller reads, so an answer says nothing of a row the caller cannot
    read."""
    # Lazy: server.auth.authz imports the op modules.
    from server.auth import authz

    reads = {
        namespace: await authz.row_in_scope(org, namespace, Role.VIEWER)
        for namespace in dict.fromkeys(sent.namespace for sent in entries)
    }
    asked = [_entry(sent) if reads[sent.namespace] else None for sent in entries]
    exists = await available(org, [e for e in dict.fromkeys(asked) if e is not None], strong=True)
    return [n for n, entry in enumerate(asked, 1) if entry is None or not exists[entry]]


def unreadable_note(position: int) -> SkillNote:
    """The refusal of one entry. Every cause gives the same note: only the position
    differs."""
    return SkillNote(
        code=UNREADABLE,
        message=(
            f"evidence entry {position} names no row this token can read: it does not "
            "exist, or its namespace is not this token's to read"
        ),
    )
