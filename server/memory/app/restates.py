"""Restated facts: a write that replaces a live value flags the live rows of other keys
that still state the replaced value.

The replaced text rides the write's own embed request, and after the write its vector
is probed as a new write's text is (`conflicts.peer_rows`), with the threshold, policy
and allowlist the write was judged by. Each row within the threshold that does not
restate the new value is flagged `conflicted` against the row that replaced it,
one-sided (`conflicts.mark_restaters`): the successor is never written, so a resolve
of the restater decides it alone. Nothing is deleted. A probe that fails leaves the
restaters unflagged and the write's answer as it was (`restates_unflagged`).

Probed: `memory.set` and `memory.update_by_id` / `memory.update` over a live value of
their own identity, and a batch's revisions and the rows of other sessions it retires
by key (`newest_wins`). See "A replaced value's restatements" in
docs/features/memory/conflicts-and-refusal.md.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

import server.memory.store as memory_repo
from server.core import leases
from server.core.ch import get_client
from server.core.error_summary import error_summary
from server.core.hashing import sha256_value_json
from server.core.logging_config import request_id_var
from server.embedding.documents import document_vectors
from server.memory.app import conflicts, conflicts_ops
from server.memory.app.provenance import writer_actor
from server.memory.domain import memory_stage
from server.memory.domain.conflicts import (
    APPEND_ONLY_POLICY,
    ConflictResult,
    WriteConfig,
    canonical,
    kept_versions,
    query_max_distance,
)
from server.memory.domain.embed_text import embedding_texts
from server.memory.domain.memory_types import DEFINITION, is_embedded
from server.memory.domain.temporal_sql import SERVED_STATUSES
from server.memory.store import conflicts as conflicts_repo
from server.memory.store import key_write_lock
from server.memory.store.conflict_resolver import key_identity
from server.observability import audit, degradations
from server.settings import settings

if TYPE_CHECKING:
    from server.memory.api.models_bulk import MemoryBulkSetInput
    from server.memory.app.bulk_rows import _BulkWriteState
    from server.memory.app.bulk_verdicts import BulkVerdictPlan
    from server.memory.app.search.clock import StageClock
    from server.memory.app.set_commit import _SetWrite
    from server.memory.store import MemoryRow

log = logging.getLogger(__name__)

AUDIT_EVENT: Final = "memory.restates_flagged"
# How long the mark of a write that holds its own key's lock waits for each restater's key
# write lock: well under the lock's own wait, since the write's answer waits for the mark
# (`_key_locks`).
LOCK_WAIT_S: Final = 1.0


@dataclass(frozen=True, slots=True)
class RestateProbe:
    """One replacement to probe: the row the write built, the replaced row's hash and
    vector, and the write's config, whose None fields the probe reads itself."""

    org: str
    namespace: str
    successor_id: str
    successor_key: str
    memory_type: str
    new_value: str  # the successor's stored value, as written
    successor_sha: str  # the mark writes nothing once the successor moved from it
    retired_sha: str  # the replaced value's, for the audit row
    retired_embedding: list[float]
    user_id: str  # the writer's: the peers are read in its scope
    op: str
    cfg: WriteConfig
    holds_key_lock: bool  # the write holds its own key's write lock across the probe


def retired_text(retired: MemoryRow, new_value: str) -> str:
    """The text memory.set embeds for `retired`'s value, or "" when `new_value` replaces
    nothing searchable: the same value (by content hash, so keys written in another order
    change nothing), a definition, or a row that has no vector."""
    stored = memory_repo.stored_value_text(retired)
    if (
        sha256_value_json(stored) == sha256_value_json(new_value)
        or retired.memory_type == DEFINITION
        or not is_embedded(retired.memory_type, str(retired.sensitivity or ""))
    ):
        return ""
    return embedding_texts(retired.memory_type, retired.value, stored, retired.memory_key)[1]


def set_retired_text(w: _SetWrite) -> str:
    """`retired_text` for a memory.set over its key's live value; "" for a write that
    probes nothing (a dry run, a proposal, a definition, an undecided write, a new key),
    so its embed request carries no extra text."""
    head = w.existing
    if (
        head is None
        or w.input.dry_run
        or w.input.proposed
        or head.status not in SERVED_STATUSES
        or w.input.memory_type == DEFINITION
        or memory_stage.row_stage(w.memory_row) == "undecided"
    ):
        return ""
    return retired_text(head, w.serialized_value)


async def embed_with_retired(
    embedder: Any, texts: list[str], retired: str
) -> tuple[list[list[float]], list[float]]:
    """The vectors of `texts`, and of the replaced text ([] without one), in one provider
    request."""
    if not retired:
        return await document_vectors(embedder, texts), []
    vectors = await document_vectors(embedder, [*texts, retired])
    return vectors[:-1], vectors[-1]


def revision_probe(
    retired: MemoryRow,
    successor: Mapping[str, Any],
    retired_embedding: list[float],
    *,
    op: str,
    cfg: WriteConfig,
    holds_key_lock: bool,
) -> RestateProbe | None:
    """The probe of a write that replaced `retired` with the version row `successor` it
    built; None when nothing searchable was replaced or the successor disputes nothing:
    not served, a definition, `high`, or undecided. `holds_key_lock`: the write holds its
    own key's write lock across the probe (a conditional write, a pin)."""
    if (
        not retired_embedding
        or str(successor.get("status") or "active") not in SERVED_STATUSES
        or successor["memory_type"] == DEFINITION
        or successor.get("sensitivity") == "high"
        or memory_stage.row_stage(successor) == "undecided"
    ):
        return None
    return RestateProbe(
        org=str(successor["org"]),
        namespace=str(successor["namespace"]),
        successor_id=str(successor["memory_id"]),
        successor_key=str(successor["memory_key"]),
        memory_type=str(successor["memory_type"]),
        new_value=str(successor["value"]),
        successor_sha=str(successor.get("content_sha256") or ""),
        retired_sha=str(retired.content_sha256 or ""),
        retired_embedding=retired_embedding,
        user_id=str(successor["user_id"]),
        op=op,
        cfg=cfg,
        holds_key_lock=holds_key_lock,
    )


def candidates(
    rows: list[dict[str, Any]],
    *,
    threshold: float,
    successor_id: str,
    verdict_peer_ids: Collection[str],
    new_value: str,
) -> list[dict[str, Any]]:
    """The peers of the replaced text a replacement flags: unpinned, decided, at or above
    the conflict threshold, neither the successor nor a peer its own verdict named, and not
    a restatement of the new value (its text in another case, spacing or punctuation, or
    its content in another key order)."""
    new_canonical, new_sha = canonical(new_value), sha256_value_json(new_value)
    out = []
    for r in rows:
        mid, value = str(r["memory_id"]), str(r["value"])
        if (
            not r.get("pinned")
            and not r.get("undecided")
            and 1.0 - float(r["dist"]) >= threshold
            and mid != successor_id
            and mid not in verdict_peer_ids
            and canonical(value) != new_canonical
            and sha256_value_json(value) != new_sha
        ):
            out.append(r)
    return out


async def flag_restaters(
    probe: RestateProbe, *, verdict_peer_ids: Collection[str] = ()
) -> list[str]:
    """Flag the rows that restate the value `probe`'s write replaced, and record them in
    one audit row. Returns the ids flagged against the successor, now or before. Never
    raises: the replacement stands, a failure leaves the restaters unflagged, and a
    restater whose key lock is not taken is left out of the mark (`_key_locks`)."""
    try:
        kept = await _restaters(probe, verdict_peer_ids)
        if not kept:
            return []
        async with _key_locks(probe, kept) as locked:
            flagged = await _mark(probe, locked) if locked else []
    except Exception as e:  # noqa: BLE001 — the replacement stands; restaters stay unflagged
        degradations.partial(probe.op, "restates_unflagged", e)
        log.warning("restates: %s %s: %s", probe.op, probe.successor_key, error_summary(e))
        return []
    if len(locked) < len(kept):
        # Not the lock's own error, which would tell the caller to retry a write that landed.
        degradations.partial(probe.op, "restates_unflagged", "a restater's key lock was not taken")
    return flagged


@contextlib.asynccontextmanager
async def _key_locks(
    probe: RestateProbe, rows: list[dict[str, Any]]
) -> AsyncIterator[list[dict[str, Any]]]:
    """The rows of `rows` whose key write lock was taken, the locks held over the mark and
    its audit row: a writer of a restater that takes its lock (the conflict resolver
    settling it, another probe's mark) writes it wholly before the mark's read or after its
    insert. Taken in lock-name order, as `conflict_resolver._pair_locks` takes a pair's,
    and each waited for the lock's own wait, so the marks that share a restater land in
    turn. A write that holds its own key's lock across its probe waits `LOCK_WAIT_S` for
    each instead: a writer that holds a restater's lock and waits for that key (the
    resolver settling the restater against the replaced row) waits with it until one wait
    ends, and the short wait bounds what the write's answer pays. A row whose lock is not
    taken is left out; the locks after it are still taken in order."""
    org, ns = probe.org, probe.namespace
    wait_s = LOCK_WAIT_S if probe.holds_key_lock else None
    keys = sorted(
        {key_identity(r) for r in rows}, key=lambda k: key_write_lock.lock_name(org, ns, *k)
    )
    held: set[tuple[str, str, str, str]] = set()
    async with contextlib.AsyncExitStack() as stack:
        for k in keys:
            with contextlib.suppress(key_write_lock.KeyBusy, leases.LeaseUnavailable):
                await stack.enter_async_context(
                    key_write_lock.key_write_locks.hold(org, ns, *k, wait_s=wait_s)
                )
                held.add(k)
        yield [r for r in rows if key_identity(r) in held]


async def _restaters(
    probe: RestateProbe, verdict_peer_ids: Collection[str]
) -> list[dict[str, Any]]:
    """The live rows to flag, read while the successor still holds the new value: the
    write's policy, threshold and allowlist, each read here only when the write's config
    lacks it. A known append_only policy reads nothing."""
    org, ns, cfg = probe.org, probe.namespace, probe.cfg
    policy, ns_row = cfg.policy, None
    if policy is None:
        ns_row = await conflicts_repo.namespace_write_row(org, ns, ch=get_client())
        policy = conflicts.policy_from(ns_row)
    if policy == APPEND_ONLY_POLICY:
        return []  # under append_only a write disputes no peer
    threshold = cfg.threshold if cfg.memory_type == probe.memory_type else None
    if threshold is None:
        threshold = (
            await conflicts.resolve_conflict_floor(org, ns, probe.memory_type, ns_row=ns_row)
        )[0]
    heads, rows = await asyncio.gather(
        memory_repo.heads_by_ids(org, ns, [probe.successor_id], strong=True),
        conflicts.peer_rows(
            org=org,
            namespace=ns,
            memory_type=probe.memory_type,
            memory_key=probe.successor_key,
            embedding=probe.retired_embedding,
            # A restatement is flagged at the threshold, never at the resolver's lower floor.
            max_distance=query_max_distance(threshold),
            user_id=probe.user_id,
        ),
    )
    head = heads.get(probe.successor_id)
    if (
        head is None
        or head.status not in SERVED_STATUSES
        or memory_repo.stored_value_text(head) != probe.new_value
    ):
        return []  # replaced or retired since the write: the new value is no claim now
    kept = candidates(
        await conflicts.without_erased(org, ns, rows),
        threshold=threshold,
        successor_id=probe.successor_id,
        verdict_peer_ids=verdict_peer_ids,
        new_value=probe.new_value,
    )
    if not kept:
        return []
    allowlisted = (
        cfg.allowlisted
        if cfg.allowlisted is not None
        else await conflicts_repo.allowlisted_peers(org, ns, probe.successor_key, ch=get_client())
    )
    return conflicts.without_exempt(kept, allowlisted, probe.new_value)


async def _mark(probe: RestateProbe, kept: list[dict[str, Any]]) -> list[str]:
    """Flag `kept` against the successor and record the rows this mark wrote."""
    marked = await conflicts.mark_restaters(
        org=probe.org,
        namespace=probe.namespace,
        successor_id=probe.successor_id,
        successor_sha=probe.successor_sha,
        peer_values={str(r["memory_id"]): str(r["value"]) for r in kept},
    )
    if marked.flagged:
        rows = {str(r["memory_id"]): r for r in kept}
        await audit.emit(
            AUDIT_EVENT,
            org=probe.org,
            namespace=probe.namespace,
            actor=writer_actor(fallback="process:loom") or "process:loom",
            subject={
                "memory_id": probe.successor_id,
                "memory_key": probe.successor_key,
                "content_sha256": probe.successor_sha,
                "retired_sha256": probe.retired_sha,
                "count": len(marked.flagged),
                "flagged": [
                    {
                        **_identity(rows[mid]),
                        "value_sha256": f.value_sha256,
                        "was_conflicted": f.was_conflicted,
                        "version": f.version,
                        "conflict_with": list(f.conflict_with),
                    }
                    for mid, f in marked.flagged.items()
                ],
                "already": [_identity(rows[mid]) for mid in marked.already],
            },
            request_id=request_id_var.get() or "",
        )
        conflicts_ops.forget_review_counts(probe.org, probe.namespace)
    return [*marked.flagged, *marked.already]


def _identity(row: Mapping[str, Any]) -> dict[str, str]:
    """A restater as the audit row names it: its id, key and identity, never its value."""
    return {c: str(row[c]) for c in ("memory_id", "memory_key", "agent", "user_id", "session_id")}


async def after_revision(probe: RestateProbe | None, landed: ConflictResult | None) -> list[str]:
    """`flag_restaters` for a revision whose verdict `landed` left it a claim of its own,
    leaving out the peers that verdict already flagged."""
    if probe is None or landed is None or landed.verdict in ("merge", "duplicate", "rejected"):
        return []
    return await flag_restaters(probe, verdict_peer_ids={p.memory_id for p in landed.peers})


async def after_set(w: _SetWrite, conflict_result: ConflictResult, cfg: WriteConfig) -> list[str]:
    """`after_revision` for a memory.set over its key's live value."""
    if w.existing is None:
        return []
    probe = revision_probe(
        w.existing,
        w.memory_row,
        w.retired_embedding,
        op="memory.set",
        cfg=cfg,
        holds_key_lock=bool(w.input.if_match_sha256 or w.input.pinned),  # `_handle_memory_set`
    )
    return await after_revision(probe, conflict_result)


def _bulk_cap(state: _BulkWriteState) -> int:
    """How many probes a batch runs: its conflict-check cap."""
    cap = state.conflict_check_cap
    return max(int(settings.bulk_conflict_check_max_entries) if cap is None else cap, 0)


def _bulk_policy(state: _BulkWriteState) -> str | None:
    """The batch's conflict policy, from the namespace row it read; None when not read."""
    return conflicts.policy_from(state.namespace_row) if state.namespace_row is not None else None


def bulk_retired_texts(state: _BulkWriteState) -> list[tuple[str, str]]:
    """(memory key, replaced text) of each live searchable value the batch revises, once
    per key, at most the batch's conflict-check cap: the texts ride the batch's one embed
    request. Empty for a batch that probes nothing (an append, a batch of proposals, a
    batch under `append_only`)."""
    if state.strict_append or state.review:
        return []  # neither reaches `flag_bulk`
    if _bulk_policy(state) == APPEND_ONLY_POLICY:
        return []  # `flag_bulk` returns before its probes
    out: dict[str, str] = {}
    for idx, *_ in state.pending:
        row, (entry, serialized, *_rest) = state.memory_rows[idx], state.entry_metas[idx]
        key = str(row["memory_key"])
        retired = state.existing_rows.get(key)
        if (
            key in out
            or retired is None
            or str(row["memory_id"]) != str(retired.memory_id)
            or retired.status not in SERVED_STATUSES
            or str(entry.memory_type) == DEFINITION
            or memory_stage.row_stage(row) == "undecided"
        ):
            continue
        if text := retired_text(retired, serialized):
            out[key] = text
    return list(out.items())[: _bulk_cap(state)]


async def flag_bulk(
    input: MemoryBulkSetInput,
    state: _BulkWriteState,
    plan: BulkVerdictPlan,
    embedder: Any,
    clock: StageClock,
    same_key_pairs: Sequence[tuple[str, str]],
) -> int:
    """`flag_restaters` for each value a batch replaced: its revisions, whose replaced texts
    rode the batch's embed request, and the rows of other sessions it retired by key
    (`same_key_pairs`, (loser, winner) ids), whose texts are embedded here in one request.
    At most the conflict-check cap of them, `bulk_conflict_check_concurrency` at a time;
    two marks that share a restater run one at a time (`_key_locks`). A batch holds no key
    lock of its own. Returns how many ids were listed. Never raises."""
    policy = _bulk_policy(state)
    if policy == APPEND_ONLY_POLICY:
        return 0  # under append_only a write disputes no peer
    try:
        items = await _bulk_items(input, state, embedder, same_key_pairs)
    except Exception as e:  # noqa: BLE001 — the batch stands; restaters stay unflagged
        degradations.partial("memory.bulk_set", "restates_unflagged", e)
        log.warning("restates: memory.bulk_set: %s", error_summary(e))
        return 0
    marks = dict(plan.conflict_marks)
    sem = asyncio.Semaphore(int(settings.bulk_conflict_check_concurrency))

    async def one(probe: RestateProbe) -> list[str]:
        async with sem:
            return await flag_restaters(probe, verdict_peer_ids=marks.get(probe.successor_id, ()))

    probes = []
    for retired, successor, vector in items:
        mt = str(successor["memory_type"])
        floor = state.floors.get(mt)
        cfg = WriteConfig(threshold=floor[0] if floor else None, policy=policy, memory_type=mt)
        probe = revision_probe(
            retired, successor, vector, op="memory.bulk_set", cfg=cfg, holds_key_lock=False
        )
        if probe is not None:
            probes.append(probe)
    listed = await asyncio.gather(*(one(p) for p in probes))
    clock.mark("restates")
    return sum(map(len, listed))


async def _bulk_items(
    input: MemoryBulkSetInput,
    state: _BulkWriteState,
    embedder: Any,
    same_key_pairs: Sequence[tuple[str, str]],
) -> list[tuple[MemoryRow, dict[str, Any], list[float]]]:
    """(replaced row, the batch row that replaced it, the replaced text's vector) for each
    revision of a live value, then each row of another session the batch retired by key."""
    rows = kept_versions(state.memory_rows)
    items = []
    for key, row in rows.items():
        retired, vector = state.existing_rows.get(key), state.retired_vectors.get(key)
        if (
            retired is not None
            and vector
            and str(row["memory_id"]) == str(retired.memory_id)
            and retired.status in SERVED_STATUSES
        ):
            items.append((retired, row, vector))
    by_id = {str(r["memory_id"]): r for r in rows.values()}
    pairs = [(loser, winner) for loser, winner in same_key_pairs if winner in by_id]
    room = _bulk_cap(state) - len(items)
    if not pairs or room <= 0:
        return items
    losers = await memory_repo.heads_by_ids(
        input.org, input.namespace, [loser for loser, _ in pairs], strong=True
    )
    lost = []
    for loser, winner in pairs:
        head = losers.get(loser)
        if head is None or head.status != "superseded" or str(head.superseded_by or "") != winner:
            continue
        if text := retired_text(head, str(by_id[winner]["value"])):
            lost.append((head, by_id[winner], text))
    lost = lost[:room]
    if lost:
        # The one provider request a batch adds: these losers are known only after its insert.
        vectors = await document_vectors(embedder, [text for *_, text in lost])
        items += [(head, row, v) for (head, row, _), v in zip(lost, vectors, strict=True)]
    return items
