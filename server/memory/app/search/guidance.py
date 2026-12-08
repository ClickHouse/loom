"""Read current evidence for the exact fact revisions served by memory.search."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from datetime import datetime
from typing import Any

from server.core.datetimes import naive_utc_now, parse_iso_dt
from server.core.hashing import hash_text
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import row_in_read_scope
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app.code_link_reads import guidance_code_states, unlinked
from server.memory.app.search.dispute_mark import apply_marks, read_marks
from server.memory.app.search.pg_validation import doc_key, doc_version
from server.memory.app.use_guidance import guidance_source_states, procedure_status_for_row
from server.memory.domain.code_change import UNLINKED, worst
from server.memory.domain.redaction_lineage import is_content_hash
from server.memory.domain.search_types import SHARED_AGENT, is_shared_row
from server.memory.domain.temporal_sql import served_statuses
from server.memory.domain.use_guidance import guidance_for_row
from server.memory.store.history import find_history_target
from server.memory.store.reads import guidance_heads
from server.memory.store.rows import IdentityKey
from server.memory.store.shared import guidance_heads as shared_guidance_heads
from server.observability import degradations

log = logging.getLogger(__name__)


def _fact_row(hit: _MemorySearchHit) -> bool:
    return hit.source in ("fact", "anchor")


def _served_digest(hit: _MemorySearchHit, parked: bool) -> str:
    return hit._guidance_content_sha256 if parked else hit._row_content_sha256


def _digest_diverges(head_digest: str, served_digest: str) -> bool:
    """Whether the head holds a different body than the one this hit served."""
    return is_content_hash(served_digest) and head_digest != served_digest


def _head_holds_hit(
    head_version: int, hit_version: int, digest: str, served: str, *, replay: bool
) -> bool | None:
    """Whether the head is the revision the hit served: None for another revision, False
    for the same revision holding a replaced body, True for the revision as served."""
    if head_version != hit_version and not (
        not replay and is_content_hash(digest) and digest == served
    ):
        return None
    return not _digest_diverges(digest, served)


def _status_kept(
    status: str, hit: _MemorySearchHit, input: MemorySearchInput, *, parked: bool
) -> bool:
    if parked and hit.status and hit.status == status:
        # Paging retains the original call's explicit diagnostic inclusion.
        return status in served_statuses(
            include_duplicates=True, include_superseded=True, include_proposed=True
        )
    return status in served_statuses(
        include_duplicates=input.include_duplicates,
        include_superseded=input.include_superseded,
        include_proposed=input.include_proposed,
    )


def _current(row: dict[str, Any], now: datetime, *, replay: bool = False) -> bool:
    if row.get("tombstoned_at") is not None or row.get("sensitivity") == "high":
        return False
    fields = ("expires_at",) if replay else ("expires_at", "valid_to")
    for field in fields:
        if (value := row.get(field)) is not None:
            until = parse_iso_dt(value)
            if until is None or until <= now:
                return False
    return True


def hit_in_read_scope(
    identity: tuple[str, ...] | list[str] | None,
    *,
    allow_unidentified: bool = False,
) -> bool:
    scope = request_scope()
    if not scope.narrowed:
        return True
    if identity is None:
        return allow_unidentified
    if len(identity) != 3:
        return False
    agent, user_id, session_id = identity
    return agent == SHARED_AGENT or row_in_read_scope(scope, user_id, session_id)


async def _read_heads[K](
    query: Coroutine[Any, Any, dict[K, dict[str, Any]]], *, timeout_s: float, parked: bool
) -> dict[K, dict[str, Any]] | None:
    try:
        return await asyncio.wait_for(query, timeout_s)
    except Exception as exc:  # noqa: BLE001 — unavailable evidence confers no approval
        log.debug("Search guidance heads unavailable: %s", type(exc).__name__)
        # a parked hit is served only on its head; a fresh one keeps guidance from its own row
        effect = "parked_hits_dropped" if parked else "guidance_heads_unread"
        degradations.partial("memory.search", effect, exc)
        return None


def _memory_evidence(
    input: MemorySearchInput,
    hits: list[_MemorySearchHit],
    keys: dict[int, IdentityKey],
    rows: dict[IdentityKey, dict[str, Any]] | None,
    *,
    replay: bool,
    parked: bool,
) -> tuple[set[int], dict[int, dict[str, Any]]]:
    denied: set[int] = set()
    now = naive_utc_now()
    evidence: dict[int, dict[str, Any]] = {}
    if rows is None:
        return denied, evidence
    for i, key in keys.items():
        row = rows.get(key)
        hit = hits[i]
        version = doc_version(hit)
        if (
            row is None
            or not _current(row, now, replay=replay)
            or (row.get("redacted_at") is not None and (not replay or row["version"] == version))
            or (
                not replay
                and not _status_kept(str(row.get("status") or ""), hit, input, parked=parked)
            )
        ):
            denied.add(i)
            continue
        digest = hash_text(row.get("content_sha256"))
        served_digest = _served_digest(hit, parked)
        held = _head_holds_hit(
            int(row.get("version") or 0), version, digest, served_digest, replay=replay
        )
        if held is False:
            denied.add(i)
        elif held:
            evidence[i] = dict(row, namespace=key[1], user_id=key[3])
            if (
                not parked
                and hit._row_chunk is None
                and is_content_hash(digest)
                and digest == served_digest
            ):
                hit._guidance_content_sha256 = digest
                hit._guidance_head_version = int(row.get("version") or 0)

    return denied, evidence


def _served_the_head(hit: _MemorySearchHit, row: dict[str, Any]) -> bool:
    served = hit._row_content_sha256
    return is_content_hash(served) and served == hash_text(row.get("content_sha256"))


async def _replay_evidence(
    keys: dict[int, IdentityKey],
    rows: dict[IdentityKey, dict[str, Any]],
    hits: list[_MemorySearchHit],
) -> dict[int, dict[str, Any]]:
    async def readable(i: int, key: IdentityKey) -> bool:
        target = await find_history_target(
            key[0], str(rows[key]["memory_id"]), doc_version(hits[i])
        )
        if target is None or target.redacted_at is not None:
            return False
        if target.expires_at is not None:
            expiry = parse_iso_dt(target.expires_at)
            if expiry is None or expiry <= naive_utc_now():
                return False
        return (
            target.org,
            target.namespace,
            target.agent,
            target.user_id,
            target.session_id,
            target.memory_key,
        ) == key

    allowed = await asyncio.gather(*(readable(i, key) for i, key in keys.items()))
    return {i: rows[key] for (i, key), keep in zip(keys.items(), allowed, strict=True) if keep}


def _shared_evidence(
    hits: list[_MemorySearchHit],
    keys: dict[int, tuple[str, str]],
    rows: dict[tuple[str, str], dict[str, Any]] | None,
    *,
    replay: bool,
    parked: bool,
) -> tuple[set[int], dict[int, dict[str, Any]]]:
    denied: set[int] = set()
    evidence: dict[int, dict[str, Any]] = {}
    if rows is None:
        return denied, evidence
    now = naive_utc_now()
    for i, key in keys.items():
        row = rows.get(key)
        if row is None or not _current(row, now, replay=replay) or row.get("superseded_by"):
            denied.add(i)
            continue
        digest = hash_text(row.get("content_sha256"))
        held = _head_holds_hit(
            int(row.get("version") or 0),
            doc_version(hits[i]),
            digest,
            _served_digest(hits[i], parked),
            replay=replay,
        )
        if held is False:
            denied.add(i)
        elif held:
            # A promoted row has its own lifecycle. Its private contributors' review
            # does not attest the shared copy and may not be readable here.
            evidence[i] = {"status": "active", "source_class": hits[i].source_class}
            if (
                not parked
                and hits[i]._row_chunk is None
                and is_content_hash(digest)
                and digest == hits[i]._row_content_sha256
            ):
                # Recorded here so a parked page can tell a replaced body from the one served.
                hits[i]._guidance_content_sha256 = digest
                hits[i]._guidance_head_version = int(row.get("version") or 0)
    return denied, evidence


async def _evidence_states(
    query: Coroutine[Any, Any, list[str]],
    evidence: dict[int, dict[str, Any]],
    timeout_s: float,
    kind: str,
) -> dict[int, str]:
    try:
        states = await asyncio.wait_for(query, timeout_s)
        return dict(zip(evidence, states, strict=True))
    except Exception as exc:  # noqa: BLE001 — missing evidence is reported as unknown
        degradations.partial("use_guidance", f"{kind}_state_unknown", exc)
        log.debug("Search guidance %s state unavailable: %s", kind, type(exc).__name__)
        return {}


async def attach_search_guidance(
    input: MemorySearchInput,
    hits: list[_MemorySearchHit],
    *,
    parked: bool = False,
    replay: bool = False,
    timeout_s: float = 0.2,
    snapshot_only: bool = False,
    same_parked_scope: bool = False,
) -> list[_MemorySearchHit]:
    """Project authorization-scoped evidence for the served window.

    Parked fact bodies are retained only when the current head still serves that revision.
    A historical read never inherits live review.
    The caller has already checked namespace membership and governed definitions.
    """
    denied = {
        i
        for i, hit in enumerate(hits)
        if (parked or hit._row_identity is not None)
        and not hit_in_read_scope(
            hit._row_identity, allow_unidentified=same_parked_scope and not _fact_row(hit)
        )
    }
    keys: dict[int, IdentityKey] = {
        i: (input.org, *doc_key(hit, input.namespace))
        for i, hit in enumerate(hits)
        if _fact_row(hit)
        and not is_shared_row(hit)
        and hit._row_identity is not None
        and doc_version(hit) > 0
        and i not in denied
    }
    shared_keys = {
        i: (hit.namespace or input.namespace, hit.memory_key)
        for i, hit in enumerate(hits)
        if _fact_row(hit) and is_shared_row(hit) and not hit.governed and doc_version(hit) > 0
    }
    rows: dict[IdentityKey, dict[str, Any]] | None = None
    shared: dict[tuple[str, str], dict[str, Any]] | None = None
    if (not replay or parked) and (keys or shared_keys):
        rows, shared = await asyncio.gather(
            _read_heads(
                guidance_heads(list(set(keys.values()))), timeout_s=timeout_s, parked=parked
            ),
            _read_heads(
                shared_guidance_heads(input.org, list(set(shared_keys.values()))),
                timeout_s=timeout_s,
                parked=parked,
            ),
        )
    denied_memory, evidence = _memory_evidence(
        input, hits, keys, rows, replay=replay, parked=parked
    )
    if parked and replay and rows is not None:
        replay_keys = {
            i: key for i, key in keys.items() if i not in denied_memory and i not in evidence
        }
        if replay_keys:
            historical = await _read_heads(
                _replay_evidence(replay_keys, rows, hits), timeout_s=timeout_s, parked=True
            )
            evidence.update(historical or {})
    denied_shared, shared_evidence = _shared_evidence(
        hits, shared_keys, shared, replay=replay, parked=parked
    )
    denied |= denied_memory | denied_shared
    evidence.update(shared_evidence)
    authorized = evidence.keys()
    if snapshot_only:
        return [hit for i, hit in enumerate(hits) if i not in denied]
    usable = {
        i: row
        for i, row in evidence.items()
        if not replay
        and not hits[i]._chunk_typed
        and hits[i]._row_chunk is None
        and (not parked or hits[i]._guidance_content_sha256)
        # Review is the head's: it applies only to the body this hit served.
        and (parked or _served_the_head(hits[i], row))
    }
    code_states: dict[int, str] = {}
    source_states: dict[int, str] = {}
    # The version of the head that holds the body each hit served: what a definition's
    # dispute mark compares with the claim it read. A replay reads no mark.
    served_versions = {i: int(row["version"]) for i, row in usable.items() if "version" in row}
    marking = read_marks(input, [] if replay else hits, served_versions, timeout_s=timeout_s)
    if usable:
        eligible = list(usable.values())
        code_states, source_states, marks = await asyncio.gather(
            _evidence_states(guidance_code_states(input.org, eligible), usable, timeout_s, "code"),
            _evidence_states(
                guidance_source_states(input.org, eligible), usable, timeout_s, "source"
            ),
            marking,
        )
    else:
        # A governed definition has no head read here and may be the only hit to mark.
        marks = await marking

    kept = []
    for i, hit in enumerate(hits):
        if i in denied or (
            parked and _fact_row(hit) and (replay or not hit.governed) and i not in authorized
        ):
            continue
        if _fact_row(hit):
            row = usable.get(i, {"status": hit.status, "source_class": hit.source_class})
            hit.use_guidance = guidance_for_row(
                row,
                code_state=code_states.get(i, "unknown"),
                source_state=source_states.get(i, "unknown"),
                procedure_status=procedure_status_for_row(row | {"memory_type": hit.memory_type}),
            )
            if parked:
                # Link state can change while the served memory revision stays the same.
                hit.code_state = worst([hit.use_guidance.freshness.code])
                # the commit the first page cached may not be the one that state rests on now
                hit.code_changed_since = ""
                hit.code_moved = []
                if unlinked(hit):  # no link state, which the rewrite left blank
                    hit.code_state = UNLINKED
        kept.append(hit)
    apply_marks(hits, marks)
    return kept
