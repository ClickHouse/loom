"""Conflicts handlers — list + resolve."""

from __future__ import annotations

import asyncio
import itertools
import logging
import time
from collections.abc import Mapping
from contextlib import AsyncExitStack, nullcontext
from datetime import datetime
from typing import Any, Literal

from server.core.ch import sequential_reads
from server.core.datetimes import naive_utc_now
from server.core.hashing import sha256_value_json as _sha256
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters, scope_and
from server.memory.api.models_conflicts import (
    ConflictBacklog,
    ConflictsAllowlistListInput,
    ConflictsAllowlistListOutput,
    ConflictsAllowlistRemoveInput,
    ConflictsAllowlistRemoveOutput,
    ConflictsBulkAcceptInput,
    ConflictsBulkAcceptOutput,
    ConflictsListInput,
    ConflictsListOutput,
    ConflictsProposeRevisionInput,
    ConflictsProposeRevisionOutput,
    ConflictsResolveInput,
    ConflictsResolveOutput,
    _AllowlistRow,
    _ConflictBulkResult,
    _ConflictCandidateMemory,
    _ConflictRevisionSuggestion,
    _ConflictRow,
)
from server.memory.app import webhooks
from server.observability import degradations
from server.operations.read_projection import project_rows
from server.settings import settings

log = logging.getLogger(__name__)

# Each count read takes the next ticket when it starts; a cached entry keeps its read's ticket.
_count_tickets = itertools.count(1)
_count_cache: dict[
    tuple[str, str, ReadFilters], tuple[float, int, tuple[int, int, dict[str, dict[str, int]]]]
] = {}
# A read whose ticket is at or below its namespace's drop, or the last full reset, caches nothing.
_counts_dropped_at: dict[tuple[str, str], int] = {}
_counts_reset_at = 0


def reset_conflicts_count_cache() -> None:
    """Tests, and a resolve that must be seen at once."""
    global _counts_reset_at
    _counts_reset_at = next(_count_tickets)
    _counts_dropped_at.clear()
    _count_cache.clear()


def forget_review_counts(org: str, namespace: str) -> None:
    """Drop the namespace's cached badge counts, one per read scope, after a decision. A count
    of that namespace read before the decision that returns after it is not cached."""
    if len(_counts_dropped_at) >= 1024:
        reset_conflicts_count_cache()  # empties the cache too, so no refused read leaves a count
    _counts_dropped_at[(org, namespace)] = next(_count_tickets)
    for key in [k for k in _count_cache if k[:2] == (org, namespace)]:
        _count_cache.pop(key, None)


async def _review_counts_cached(
    repo: Any, org: str, namespace: str, scope: ReadFilters, *, fresh: bool = False
) -> tuple[int, int, dict[str, dict[str, int]]]:
    """Review counts and the row backlog split, cached together per read scope."""
    key = (org, namespace, scope)
    hit = _count_cache.get(key)
    now = time.monotonic()
    if not fresh and hit is not None and now - hit[0] < settings.memory_conflicts_count_ttl_s:
        return hit[2]
    ticket = next(_count_tickets)
    with sequential_reads() if fresh else nullcontext():
        conflicted, proposed = await repo.count_review(org, namespace, scope=scope)
        backlog = await repo.count_conflict_backlog(org, namespace, scope=scope)
    counts = (int(conflicted), int(proposed), backlog)
    hit = _count_cache.get(key)
    dropped = max(_counts_reset_at, _counts_dropped_at.get((org, namespace), 0))
    if ticket <= dropped or (hit is not None and hit[1] > ticket):
        return counts  # a decision came after this read began, or a newer read is cached
    if len(_count_cache) > 1024:
        _count_cache.clear()
    _count_cache[key] = (now, ticket, counts)
    return counts


async def handle_conflicts_list(
    input: ConflictsListInput,
) -> ConflictsListOutput:
    from server.memory.store import conflicts as conflicts_repo
    from server.memory.store import parse_memory_value

    scope = request_scope()
    if input.keys_only:
        # Keys for the cards' chips, no value column.
        keys = await conflicts_repo.conflicted_keys(input.org, input.namespace, scope=scope)
        return ConflictsListOutput(rows=[], keys=keys)
    if input.count_only:
        # The sidebar badge wants its numbers every minute from every open tab. One count per
        # (org, namespace) per `memory_conflicts_count_ttl_s` serves them all, and the count
        # reads no value column — reading the rows costs ~33 MB per tick on a large namespace.
        # The same read counts the pending proposals, so the Review queue badge is one request.
        total, proposals, backlog = await _review_counts_cached(
            conflicts_repo, input.org, input.namespace, scope, fresh=input.fresh
        )
        return ConflictsListOutput(
            rows=[],
            total=total,
            proposals=proposals,
            backlog=ConflictBacklog.model_validate(backlog),
        )
    rows = await conflicts_repo.list_conflicted(
        input.org,
        input.namespace,
        before_version=input.before_version,
        limit=input.limit + 1,
        scope=scope,
    )
    has_next = len(rows) > input.limit
    if has_next:
        rows = rows[: input.limit]
    out_rows = [
        _ConflictRow(
            memory_id=str(r["memory_id"]),
            memory_key=r["memory_key"],
            memory_type=r["memory_type"],
            value=parse_memory_value(r["value"]),
            version=int(r["version"]),
            pinned=bool(r["pinned"]),
            created_at=r["created_at"],
            conflict_with=[str(p) for p in r["conflict_with"]],
            content_sha256=_sha256(r["value"]) if r["value"] else "",
            sensitivity=r["sensitivity"],
            capture_origin=str(r.get("capture_origin") or ""),
        )
        for r in rows
    ]
    next_before = out_rows[-1].version if has_next and out_rows else None
    project_rows(
        out_rows, _ConflictRow, input.fields, always=frozenset({"memory_key", "sensitivity"})
    )
    return ConflictsListOutput(rows=out_rows, next_before_version=next_before)


async def handle_conflicts_propose_revision(
    input: ConflictsProposeRevisionInput,
) -> ConflictsProposeRevisionOutput:
    """Return non-destructive revise/contract/allow suggestions."""

    from server.core.ch import get_client
    from server.memory.store import conflicts as conflicts_repo

    target = await conflicts_repo.lookup_target(input.org, input.namespace, input.memory_id)
    if target is None:
        return ConflictsProposeRevisionOutput(found=False)

    peer_ids = list(target.conflict_with)
    if input.peer_id:
        peer_ids = [p for p in peer_ids if p == input.peer_id]
    ids = [input.memory_id, *peer_ids]
    if not ids:
        return ConflictsProposeRevisionOutput(found=False)

    ch = get_client()
    params: dict[str, Any] = {
        "org": input.org,
        "ns": input.namespace,
        "ids": ids,
        "target": input.memory_id,
    }
    # The request's read scope binds these rows as it binds conflicts.list.
    in_scope = scope_and(request_scope(), params)
    rows = await ch.query_all(
        f"""
        -- `AS mid`, not `AS memory_id`: a same-name alias SHADOWS the column,
        -- so `memory_id IN {{ids:Array(UUID)}}` would compare the String alias
        -- against UUIDs and match nothing (see live_edges_for_path in
        -- server/code/store/index/edges.py).
        SELECT toString(memory_id) AS mid, memory_key, value,
               pinned, created_at
        FROM loom.memory FINAL
        WHERE org = {{org:String}}
          AND namespace = {{ns:String}}
          AND memory_id IN {{ids:Array(UUID)}}
          AND tombstoned_at IS NULL
          -- A high value is readable by key only, not as a revision suggestion.
          AND sensitivity != 'high'
          {in_scope}
        ORDER BY memory_id = {{target:UUID}} DESC, created_at DESC
        """,
        params=params,
    )
    if not rows:
        return ConflictsProposeRevisionOutput(found=False)

    from server.memory.store import parse_memory_value

    memories: list[_ConflictCandidateMemory] = []
    for i, r in enumerate(rows, start=1):
        value = parse_memory_value(r.get("value"))
        memories.append(
            _ConflictCandidateMemory(
                local_id=i,
                memory_id=str(r["mid"]),
                memory_key=str(r["memory_key"]),
                value=value,
                pinned=bool(r.get("pinned") or False),
                created_at=r["created_at"],
            )
        )

    target_mem = next((m for m in memories if m.memory_id == input.memory_id), None)
    if target_mem is None:
        # The target is high or outside the read scope: not found, whatever its peers are.
        return ConflictsProposeRevisionOutput(found=False)
    peer_mems = [m for m in memories if m.memory_id != target_mem.memory_id]
    peer_local_ids = [m.local_id for m in peer_mems]

    suggestions: list[_ConflictRevisionSuggestion] = []
    pinned_peers = [m for m in peer_mems if m.pinned]
    if target_mem.pinned and peer_mems:
        suggestions.append(
            _ConflictRevisionSuggestion(
                decision="revise",
                target_local_id=target_mem.local_id,
                peer_local_ids=peer_local_ids,
                rationale=(
                    "target memory is pinned, so treat it as authoritative "
                    "unless a reviewer says otherwise"
                ),
            )
        )
    elif pinned_peers:
        suggestions.append(
            _ConflictRevisionSuggestion(
                decision="contract",
                target_local_id=target_mem.local_id,
                peer_local_ids=[m.local_id for m in pinned_peers],
                rationale=(
                    "a conflicting peer is pinned, so contract the target "
                    "unless the reviewer confirms the target supersedes it"
                ),
            )
        )
    elif any(m.memory_key == target_mem.memory_key for m in peer_mems):
        suggestions.append(
            _ConflictRevisionSuggestion(
                decision="revise",
                target_local_id=target_mem.local_id,
                peer_local_ids=peer_local_ids,
                rationale=(
                    "same memory_key conflict; newest target should usually revise older peers"
                ),
            )
        )
    elif peer_mems:
        suggestions.append(
            _ConflictRevisionSuggestion(
                decision="allow",
                target_local_id=target_mem.local_id,
                peer_local_ids=peer_local_ids,
                rationale=(
                    "different memory_keys may be compatible distinctions; "
                    "reviewer should allow if both can coexist"
                ),
            )
        )

    return ConflictsProposeRevisionOutput(
        found=True,
        memories=memories,
        suggestions=suggestions,
    )


async def _live_peers(input: ConflictsResolveInput, peers: list[str]) -> list[str] | None:
    """The peers still live in the body's namespace, the only one a resolve reads or
    writes: a conflict is surfaced within one namespace, whose ADMIN the transport
    checked, and a namespace restored from another's snapshot keeps the memory ids.
    None when the target is not live there either."""
    import server.memory.store as memory_repo

    async def live(memory_id: str) -> bool:
        row = await memory_repo.get_by_id(
            memory_id, org=input.org, namespace=input.namespace, fresh=True, scope=WHOLE_NAMESPACE
        )
        return row is not None

    # Read from the authority: `lookup_target` reads ClickHouse, which may not hold the
    # Postgres authority's delete of the target yet.
    if not await live(input.memory_id):
        return None
    return [p for p in peers if await live(p)]


async def handle_conflicts_resolve(
    input: ConflictsResolveInput,
    *,
    expected_sha256: dict[str, str] | None = None,
    write_fence_locked: set[str] | None = None,
) -> ConflictsResolveOutput:
    """Three decision paths:

    revise:   the chosen memory wins. Peers become tombstoned.
    contract: the chosen memory is wrong. It becomes tombstoned;
              peers restored to active.
    allow:    both are legitimately distinct. Flip ALL back to active.
    """
    from server.memory.store import conflicts as conflicts_repo

    now = naive_utc_now()
    reason = (input.reason or "")[:512]
    by = (input.resolved_by or "")[:128]
    audit_note = f"resolve:{input.decision}:{reason}:{by}"

    # Look up the target + its conflict_with set; the resolve fans
    # out to either every peer or just the one named in `peer_id`.
    unresolved = ConflictsResolveOutput(
        resolved=False, decision=input.decision, affected_memory_ids=[]
    )
    target = await conflicts_repo.lookup_target(input.org, input.namespace, input.memory_id)
    if target is None:
        return unresolved
    all_peers = list(target.conflict_with)
    if input.peer_id and input.peer_id not in all_peers:
        # A stale or foreign peer id must not widen the resolve to every peer.
        return unresolved
    peers = await _live_peers(input, [input.peer_id] if input.peer_id else all_peers)
    if peers is None:
        return unresolved
    if expected_sha256 is not None and not set(expected_sha256).issubset({input.memory_id, *peers}):
        return unresolved
    affected: list[str] = []

    # The tombstones are announced as soon as they are in, before the kept side's status
    # change: a retry finds the tombstoned side gone and would not announce it. The rows a
    # resolve keeps live change only their status, as on memory.verify: no event.
    ns = input.namespace
    if input.decision == "revise":

        def skip_locked(row: Any) -> bool:
            locked = expected_sha256 is not None and _bulk_loser_is_locked(row, input.memory_id)
            if locked and write_fence_locked is not None:
                write_fence_locked.add(str(row.memory_id))
            return locked

        tombstoned = await conflicts_repo.tombstone_ids(
            input.org,
            peers,
            audit_note,
            now,
            namespace=ns,
            expected_sha256=expected_sha256,
            skip=skip_locked if expected_sha256 is not None else None,
        )
        expected_peers = set(expected_sha256 or {}) & set(peers)
        if expected_sha256 is not None and len(tombstoned) != len(expected_peers):
            return unresolved
        await webhooks.announce([("memory.tombstoned", row) for row in tombstoned])
        affected.extend(peers)
        await conflicts_repo.mark_active_by_ids(input.org, [input.memory_id], namespace=ns)
        affected.append(input.memory_id)

    elif input.decision == "contract":
        tombstoned = await conflicts_repo.tombstone_ids(
            input.org, [input.memory_id], audit_note, now, namespace=ns
        )
        await webhooks.announce([("memory.tombstoned", row) for row in tombstoned])
        affected.append(input.memory_id)
        await conflicts_repo.mark_active_by_ids(input.org, peers, namespace=ns)
        affected.extend(peers)

    else:  # allow
        # Record the pair in conflict_allowlist so check_on_commit skips
        # them on future writes.
        all_ids = [input.memory_id, *peers]
        await conflicts_repo.mark_active_by_ids(input.org, all_ids, namespace=ns)
        affected.extend(all_ids)
        if peers:
            await _allow_pairs(input, peers, now=now, by=by, reason=reason or audit_note)

    # The badge's cached counts are stale now.
    forget_review_counts(input.org, input.namespace)
    total: int | None = None
    try:
        # fresh reads with sequential consistency, so the count sees the writes above
        total, _, _ = await _review_counts_cached(
            conflicts_repo, input.org, input.namespace, request_scope(), fresh=True
        )
    except Exception as e:  # noqa: BLE001 — the count never fails an applied resolve
        degradations.partial("conflicts.resolve", "total_unread", e)
        log.warning("conflicts.resolve: conflicted count failed for %s: %s", input.memory_id, e)
    return ConflictsResolveOutput(
        resolved=True,
        decision=input.decision,
        affected_memory_ids=affected,
        resolved_at=now,
        total=total,
    )


async def handle_conflicts_bulk_accept(
    input: ConflictsBulkAcceptInput,
) -> ConflictsBulkAcceptOutput:
    """Accept current hash-only resolver update suggestions independently.

    The transport requires ADMIN and authorizes the named namespace. Each item is
    checked against the latest pair judgement, current row hashes, flags, pins and Undo
    records before delegating the actual state change to the existing resolve handler.
    """
    results: list[_ConflictBulkResult] = []
    grouped: dict[tuple[str, str], list[Any]] = {}
    for item in input.items:
        pair = (
            (item.memory_id, item.peer_id)
            if item.memory_id < item.peer_id
            else (item.peer_id, item.memory_id)
        )
        grouped.setdefault(pair, []).append(item)
    selected: dict[tuple[str, str], Any] = {}
    from server.memory.store import conflicts as conflicts_repo

    for pair, items in grouped.items():
        event = await conflicts_repo.latest_resolver_pair_audit(
            input.org, input.namespace, pair[0], pair[1]
        )
        direction = ""
        if event is not None:
            import json

            direction = str(json.loads(str(event.get("subject") or "{}")).get("memory_id") or "")
        selected[pair] = next((item for item in items if item.memory_id == direction), items[0])
    seen: set[tuple[str, str]] = set()
    for item in input.items:
        pair = (
            (item.memory_id, item.peer_id)
            if item.memory_id < item.peer_id
            else (item.peer_id, item.memory_id)
        )
        if not _bulk_item_selected(pair, item, selected, seen):
            results.append(_bulk_accept_result(item, "failed", "Duplicate item"))
            continue
        try:
            results.append(await _accept_bulk_item(input, item))
        except Exception as e:  # noqa: BLE001 — one item failure must not stop independent selections
            from server.memory.store.pg_memory import AdmissionContendedError

            if isinstance(e, AdmissionContendedError):
                results.append(
                    _bulk_accept_result(item, "stale", "A memory changed during acceptance")
                )
                continue
            log.warning("conflicts.bulk_accept: item failed for %s: %s", item.memory_id, e)
            results.append(_bulk_accept_result(item, "failed", "Item could not be resolved"))
    return ConflictsBulkAcceptOutput(
        results=results,
        requested=len(results),
        resolved=sum(r.status == "resolved" for r in results),
        stale=sum(r.status == "stale" for r in results),
        failed=sum(r.status == "failed" for r in results),
    )


def _bulk_accept_result(
    item: Any, status: Literal["resolved", "stale", "failed"], reason: str = ""
) -> _ConflictBulkResult:
    return _ConflictBulkResult(
        memory_id=item.memory_id, peer_id=item.peer_id, status=status, reason=reason
    )


async def _accept_bulk_item(input: ConflictsBulkAcceptInput, item: Any) -> _ConflictBulkResult:
    from server.memory.app.provenance import writer_actor
    from server.observability import audit

    stale_reason = await _bulk_suggestion_stale_reason(input, item)
    if stale_reason:
        return _bulk_accept_result(item, "stale", stale_reason)
    applied = await _resolve_current_bulk_pair(input, item)
    if isinstance(applied, _ConflictBulkResult):
        return applied
    if not applied.resolved:
        return _bulk_accept_result(item, "stale", "Conflict is no longer open")
    await audit.emit(
        "memory.conflict_suggestion_accepted",
        org=input.org,
        namespace=input.namespace,
        actor=writer_actor("process:loom"),
        subject={
            "memory_id": item.memory_id,
            "peer_id": item.peer_id,
            "memory_sha256": item.memory_sha256,
            "peer_sha256": item.peer_sha256,
            "suggestion_hash": item.suggestion_hash,
            "decision": "revise",
        },
    )
    return _bulk_accept_result(item, "resolved")


async def _bulk_suggestion_stale_reason(input: ConflictsBulkAcceptInput, item: Any) -> str | None:
    import json

    from server.memory.store import conflicts as conflicts_repo
    from server.observability import audit

    event = await conflicts_repo.latest_resolver_pair_audit(
        input.org, input.namespace, item.memory_id, item.peer_id
    )
    stored_hash = event.get("row_hash", "") if event else ""
    if isinstance(stored_hash, bytes):
        stored_hash = stored_hash.decode("utf-8")
    if event is None or str(stored_hash).rstrip("\x00") != item.suggestion_hash:
        return "Resolver suggestion changed"
    if not audit.row_matches_hash(event):
        return "Resolver audit record failed verification"
    subject = json.loads(str(event["subject"]))
    pair_record = (
        next(
            (p for p in subject.get("pairs", []) if str(p.get("peer_id")) == item.peer_id),
            None,
        )
        if str(subject.get("memory_id")) == item.memory_id
        else None
    )
    eligible = bool(
        pair_record
        and pair_record.get("action") == "flag"
        and pair_record.get("verdict") == "update"
        and pair_record.get("same_entity") is True
        and pair_record.get("same_attribute") is True
        and str(subject.get("content_sha256") or "") == item.memory_sha256
        and str(pair_record.get("memory_sha256") or "") == item.memory_sha256
        and str(pair_record.get("peer_sha256") or "") == item.peer_sha256
    )
    return None if eligible else "Suggestion is not an eligible update"


async def _resolve_current_bulk_pair(
    input: ConflictsBulkAcceptInput, item: Any
) -> ConflictsResolveOutput | _ConflictBulkResult:
    import server.memory.store as memory_repo
    from server.memory.app import conflict_resolver as resolver
    from server.memory.app.provenance import writer_actor
    from server.memory.store import conflict_resolver as resolver_queue
    from server.memory.store.key_write_lock import key_write_locks, lock_name

    rows = await _bulk_memory_pair(memory_repo, input, item)
    winner, loser = rows
    if winner is None or loser is None or winner.tombstoned_at or loser.tombstoned_at:
        return _bulk_accept_result(item, "stale", "A memory is no longer live")
    names = sorted(
        {resolver_queue.key_identity(winner), resolver_queue.key_identity(loser)},
        key=lambda key: lock_name(input.org, input.namespace, *key),
    )
    async with AsyncExitStack() as stack:
        for identity in names:
            await stack.enter_async_context(
                key_write_locks.hold(input.org, input.namespace, *identity)
            )
        winner, loser = await _bulk_memory_pair(memory_repo, input, item)
        if not _bulk_pair_is_current(winner, loser, item):
            return _bulk_accept_result(item, "stale", "Memory revision or conflict changed")
        if _bulk_pair_is_protected(winner, loser):
            return _bulk_accept_result(item, "failed", "A memory is protected from bulk acceptance")
        order = await resolver._assertion_order(input.org, input.namespace, [winner, loser])
        if resolver._undone(winner, loser, order.when, order.undos):
            return _bulk_accept_result(item, "failed", "An Undo or erasure protects this pair")
        if await resolver_queue.under_erasure(input.org):
            return _bulk_accept_result(item, "failed", "An Undo or erasure protects this pair")
        write_fence_locked: set[str] = set()
        resolved = await handle_conflicts_resolve(
            ConflictsResolveInput(
                org=input.org,
                namespace=input.namespace,
                memory_id=item.memory_id,
                peer_id=item.peer_id,
                decision="revise",
                reason="resolver suggestion accepted",
                resolved_by=writer_actor(),
            ),
            expected_sha256={
                item.memory_id: item.memory_sha256,
                item.peer_id: item.peer_sha256,
            },
            write_fence_locked=write_fence_locked,
        )
        if write_fence_locked:
            return _bulk_accept_result(
                item,
                "failed",
                "A memory lock protects this pair from bulk acceptance",
            )
        return resolved


async def _bulk_memory_pair(
    repo: Any, input: ConflictsBulkAcceptInput, item: Any
) -> tuple[Any, Any]:
    return await asyncio.gather(
        repo.get_by_id(
            item.memory_id,
            org=input.org,
            namespace=input.namespace,
            scope=WHOLE_NAMESPACE,
            fresh=True,
            strong=True,
        ),
        repo.get_by_id(
            item.peer_id,
            org=input.org,
            namespace=input.namespace,
            scope=WHOLE_NAMESPACE,
            fresh=True,
            strong=True,
        ),
    )


def _bulk_pair_is_current(winner: Any, loser: Any, item: Any) -> bool:
    return (
        winner is not None
        and loser is not None
        and str(winner.content_sha256 or "") == item.memory_sha256
        and str(loser.content_sha256 or "") == item.peer_sha256
        and str(winner.status) == "conflicted"
        and str(loser.status) == "conflicted"
        and item.peer_id in {str(peer) for peer in winner.conflict_with}
        and item.memory_id in {str(peer) for peer in loser.conflict_with}
    )


def _bulk_pair_is_protected(winner: Any, loser: Any) -> bool:
    return any(row.pinned or str(row.sensitivity or "") == "high" for row in (winner, loser))


def _bulk_item_selected(
    pair: tuple[str, str],
    item: Any,
    selected: Mapping[tuple[str, str], Any],
    seen: set[tuple[str, str]],
) -> bool:
    """Consume a pair only when its latest resolver direction is selected."""
    if pair in seen or selected[pair] is not item:
        return False
    seen.add(pair)
    return True


def _bulk_loser_is_locked(row: Any, winner_id: str) -> bool:
    """Recheck the losing head's deletion lock at the tombstone write fence."""
    if str(row.memory_id) == winner_id:
        return False
    from server.memory.domain.lock import refuses_retirement

    return refuses_retirement(row)


async def _allow_pairs(
    input: ConflictsResolveInput, peers: list[str], *, now: datetime, by: str, reason: str
) -> None:
    """Allowlist the target's key against each peer's: the conflict check skips the pair
    from now on."""
    from server.memory.store import conflicts as conflicts_repo

    key_by_id = await conflicts_repo.lookup_keys_for_ids(
        input.org, [input.memory_id, *peers], namespace=input.namespace
    )
    target_key = key_by_id.get(input.memory_id)
    if not target_key:
        return
    rows = []
    for peer_id in peers:
        peer_key = key_by_id.get(peer_id)
        if not peer_key or peer_key == target_key:
            continue
        a, b = (target_key, peer_key) if target_key < peer_key else (peer_key, target_key)
        rows.append(
            {
                "org": input.org,
                "namespace": input.namespace,
                "memory_key_a": a,
                "memory_key_b": b,
                "allowed_at": now,
                "allowed_by": by,
                "reason": reason,
                "tombstoned_at": None,
            }
        )
    await conflicts_repo.allowlist_insert(rows)


async def handle_conflicts_allowlist_list(
    input: ConflictsAllowlistListInput,
) -> ConflictsAllowlistListOutput:
    from server.memory.store import conflicts as conflicts_repo

    rows = await conflicts_repo.allowlist_list(
        input.org,
        input.namespace,
        limit=input.limit,
    )
    return ConflictsAllowlistListOutput(
        rows=[
            _AllowlistRow(
                memory_key_a=r["memory_key_a"],
                memory_key_b=r["memory_key_b"],
                allowed_at=r["allowed_at"],
                allowed_by=r["allowed_by"],
                reason=r["reason"],
            )
            for r in rows
        ]
    )


async def handle_conflicts_allowlist_remove(
    input: ConflictsAllowlistRemoveInput,
) -> ConflictsAllowlistRemoveOutput:
    """Soft-delete an allow pair via tombstoned_at. Canonicalize the
    pair so callers can pass keys in any order — the stored row has
    (min, max) regardless."""
    from server.memory.store import conflicts as conflicts_repo

    a, b = (
        (input.memory_key_a, input.memory_key_b)
        if input.memory_key_a < input.memory_key_b
        else (input.memory_key_b, input.memory_key_a)
    )
    # Check existence first so we return removed=False rather than the
    # mutation silently no-op'ing.
    if not await conflicts_repo.allowlist_exists(
        input.org,
        input.namespace,
        a,
        b,
    ):
        return ConflictsAllowlistRemoveOutput(removed=False)
    now = naive_utc_now()
    audit_note = f"unallow:{(input.reason or '')[:256]}:{(input.removed_by or '')[:128]}"
    await conflicts_repo.allowlist_remove(
        input.org,
        input.namespace,
        a,
        b,
        audit_note,
        now,
    )
    return ConflictsAllowlistRemoveOutput(removed=True)
