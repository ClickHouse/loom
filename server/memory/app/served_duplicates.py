"""Duplicates are not served.

Set-time dedup at 0.97 cosine inserts a near-copy as `status='duplicate'`
with `duplicate_of` naming the canonical, and tells the writer so. If reads
ignored that status, duplicates would be returned by memory.search and
memory.list and recalled as often as the canonical.

This module is the read-side rule: a search window carries no `duplicate`
row unless the call asks (`include_duplicates`); the duplicate's canonical
takes its slot when it is active and not already in the pool, disclosed as
`resolved_from`; memory.list skips them; memory.get keeps returning the
exact row and names the canonical. The status of a row is read from the
memory authority's head (`loom.memory_current` under Postgres, `loom.memory`
under ClickHouse), never from the search leg's mirror: older duplicates carry
`active` in `memory_embeddings`, so the leg's own predicate — tightened here as
well — cannot see them. Both lookups stay inside the request's read scope: a
canonical another user (or session) owns is treated as gone, never named.
"""

from __future__ import annotations

import logging
from typing import Any

from server.core import pg
from server.core.naming import target_of
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import ReadFilters
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app.retrieval.search import speaker_from_tags
from server.memory.domain.memory_types import excluded_from_unfiltered_search
from server.memory.domain.provenance import fenced_class
from server.memory.domain.search_parsing import _iso_date
from server.memory.domain.search_types import (
    TAG_DEMOTION,
    RowKey,
    hit_row_key,
    names_row,
    record_row_key,
)
from server.memory.domain.trust import attests
from server.memory.store import categories, pg_memory
from server.memory.store.dedup import CanonicalRow, DuplicateStatus
from server.observability import degradations

log = logging.getLogger(__name__)


def hide_duplicates(input: Any) -> bool:
    """Whether this read hides `duplicate` rows: always, unless the caller
    asked for them (`include_duplicates`)."""
    return not bool(getattr(input, "include_duplicates", False))


def _is_fact_hit(h: Any) -> bool:
    return (getattr(h, "source", "fact") or "fact") == "fact" and not str(
        getattr(h, "memory_key", "") or ""
    ).startswith("chunk:")


def _hit_ns(h: Any, default_ns: str) -> str:
    return str(getattr(h, "namespace", "") or default_ns)


def _excerpt_of(value: Any, memory_key: str) -> str:
    """The canonical's excerpt, built the way its own embedding row was."""
    from server.memory.domain.excerpt import build_excerpt

    raw = value if isinstance(value, str) else str(value)
    return build_excerpt(raw, memory_key=memory_key)


def _substitute(h: Any, row: CanonicalRow, ns: str) -> _MemorySearchHit:
    """Rank the canonical in the duplicate's place. Only relevance carries
    over. The speaker, time, passage and provenance belong to the text."""
    parts = dict(h.score_components)
    score = h.rank_score
    if "named_match" in parts:
        del parts["named_match"]
        score -= parts.pop("identifier_lift", 0.0) + parts.pop("fact_first_lift", 0.0)
        parts["rank_score"] = score
    out = _MemorySearchHit(
        memory_key=row.memory_key,
        memory_type=row.memory_type or str(h.memory_type),
        content_excerpt=_excerpt_of(row.value, row.memory_key),
        distance=h.distance,
        similarity=h.similarity,
        rank_score=score,
        score_components=parts,
        status="active",
        version=row.version,
        created_at=row.created_at,
        valid_at=_iso_date(row.valid_at),
        temporal_anchor=_iso_date(row.temporal_anchor),
        temporal_confidence=row.temporal_confidence,
        session_id=row.session_id,
        speaker=speaker_from_tags(row.tags),
        about_other="about:other" in row.tags,
        source_class=fenced_class(row.source_class),
        source_resource_id=row.source_resource_id,
        verified=attests(row.verified_by, row.verified_sha256, row.content_sha256),
        namespace=getattr(h, "namespace", "") or "",
        tags=list(row.tags) if getattr(h, "tags", None) is not None else None,
        resolved_from=str(h.memory_key),
    )
    out._row_tags = row.tags
    out._row_entities = row.entities
    out._row_agent = row.agent
    out._row_scope = "private"
    out._row_identity = (row.agent, row.user_id, row.session_id)
    out._row_namespace = row.namespace or ns
    out._row_content_sha256 = row.content_sha256
    return out


_Truth = dict[RowKey, DuplicateStatus]
_Canon = dict[tuple[str, str], CanonicalRow]


async def _canonicals(
    org: str, namespaces: list[str], ids: list[str], scope: ReadFilters
) -> _Canon:
    import server.memory.store as memory_repo

    rows = await memory_repo.canonical_rows_by_ids(org, namespaces, ids, scope=scope)
    # A high canonical is readable by key only: its duplicate is hidden with no substitute.
    # Keyed by target: a hit names it, while a labelled canonical is stored in the shadow.
    return {(target_of(r.namespace), r.canonical_id): r for r in rows if r.sensitivity != "high"}


async def _matching_canonicals(input: MemorySearchInput, rows: _Canon) -> _Canon:
    """Substitutions enter after the search legs. Check the same bounds
    here. The remaining tag, time and review checks run on the whole pool."""
    excluded = set(input.exclude_keys)
    sessions = set(input.session_ids)
    hidden = set(excluded_from_unfiltered_search())

    def eligible(row: CanonicalRow) -> bool:
        if row.memory_key in excluded:
            return False
        if input.memory_type:
            if row.memory_type != input.memory_type:
                return False
        elif row.memory_type in hidden:
            return False
        return (
            input.scope == "private"
            and (input.agent in {"*", "-"} or row.agent == input.agent)
            and (input.user_id is None or row.user_id == input.user_id)
            and (input.session_id is None or row.session_id == input.session_id)
            and (not sessions or row.session_id in sessions)
            and (input.run_id in {None, "-"} or row.run_id == input.run_id)
        )

    candidates = {key: row for key, row in rows.items() if eligible(row)}
    if not input.category or input.category_soft:
        return candidates
    # Category membership is by key in one target namespace. Only an
    # exchange under a hard category asks for these links.
    keys: dict[str, list[str]] = {}
    for row in candidates.values():
        keys.setdefault(target_of(row.namespace), []).append(row.memory_key)
    keep: set[tuple[str, str]] = set()
    for ns, names in keys.items():
        registered = await categories.registered_ids(input.org, ns, [input.category])
        if cid := registered.get(input.category):
            live = await categories.link_states(input.org, ns, names)
            keep.update((ns, name) for name in names if live.get((name, cid)))
    return {
        key: r for key, r in candidates.items() if (target_of(r.namespace), r.memory_key) in keep
    }


def _is_duplicate(t: DuplicateStatus | None) -> bool:
    return t is not None and t.status == "duplicate"


async def hide_pool_duplicates(ctx: Any) -> None:
    """Drop the pool's duplicate rows and seat their canonicals before the
    window is cut (after `exclude_keys`), so the window stays
    `top_k` long. One read of the pooled rows; a second, over the
    canonical ids, only when a duplicate was in the pool. Fail-open: a failed
    read leaves the pool as the legs ranked it."""
    input = ctx.input
    if not hide_duplicates(input):
        return
    facts = [h for h in ctx.all_hits if _is_fact_hit(h)]
    if not facts:
        return
    ns_default = str(input.namespace)
    scope = request_scope()
    try:
        import server.memory.store as memory_repo

        # a fact hit whose leg read no identity is not judged
        rows = [hit_row_key(h, ns_default) for h in facts if names_row(h)]
        if pg.enabled():
            found = await pg_memory.duplicate_status(input.org, rows, scope=scope)
        else:
            found = await memory_repo.status_by_rows(input.org, rows, scope=scope)
        truth: _Truth = {record_row_key(r): r for r in found}
    except Exception as e:  # noqa: BLE001 — hiding is a filter, never a failure
        degradations.partial("memory.search", "duplicates_unhidden", e)
        log.warning("memory.search: duplicate status read failed: %s", e)
        return
    dups = [h for h in facts if _is_duplicate(truth.get(hit_row_key(h, ns_default)))]
    if not dups:
        return
    canon: _Canon = {}
    ids = [truth[hit_row_key(h, ns_default)].canonical_id for h in dups]
    try:
        available = await _canonicals(
            input.org, sorted({_hit_ns(h, ns_default) for h in dups}), ids, scope
        )
        canon = await _matching_canonicals(input, available)
    except Exception as e:  # noqa: BLE001 — hiding is a filter, never a failure
        degradations.partial("memory.search", "canonicals_dropped", e)
        log.warning("memory.search: canonical read failed: %s", e)
    ctx.all_hits = _rewrite_pool(ctx.all_hits, dups, truth, canon, input, ctx.actual_work)


def _rewrite_pool(
    hits: list[Any],
    dups: list[Any],
    truth: _Truth,
    canon: _Canon,
    input: MemorySearchInput,
    work: dict[str, Any],
) -> list[Any]:
    from server.memory.app.search.knobs import tag_demoted

    ns_default = str(input.namespace)
    dup_ids = {id(h) for h in dups}
    present = {hit_row_key(h, ns_default) for h in hits if id(h) not in dup_ids}
    out: list[Any] = []
    moved: list[_MemorySearchHit] = []
    resolved = 0
    for h in hits:
        if id(h) not in dup_ids:
            out.append(h)
            continue
        ns = _hit_ns(h, ns_default)
        cid = truth[hit_row_key(h, ns_default)].canonical_id
        row = canon.get((ns, cid))
        if row is None:
            continue
        canonical = record_row_key(row)
        if canonical in present:
            continue
        present.add(canonical)
        seated = _substitute(h, row, ns)
        demote = tag_demoted(input, seated)
        if demote != tag_demoted(input, h):
            # Rebuild from similarity. A fused score need not include the full
            # penalty the query put on a noisy copy.
            base = 1.0 - seated.distance
            seated.rank_score = base + (TAG_DEMOTION if demote else 0.0)
            seated.score_components = {"semantic": base, "rank_score": seated.rank_score}
        (moved if seated.rank_score != h.rank_score else out).append(seated)
        resolved += 1
    # Leave all other relative positions intact, including any external rerank.
    for hit in moved:
        at = next((i for i, other in enumerate(out) if other.rank_score < hit.rank_score), len(out))
        out.insert(at, hit)
    work["duplicates_hidden"] = len(dups)
    work["duplicates_resolved"] = resolved
    return out


async def canonical_keys_for(org: str, namespace: str, canonical_ids: list[str]) -> dict[str, str]:
    """`duplicate_of` id → the canonical's memory_key, for the ids whose row
    is live, active and inside the request's read scope; a missing id means
    the canonical is gone to this read (the orphan case
    `memory.resolve_orphan_duplicates` re-activates, or another user's row), or
    is itself conflicted or a duplicate."""
    ids = sorted({str(i) for i in canonical_ids if i})
    if not ids:
        return {}
    import server.memory.store as memory_repo

    rows = await memory_repo.canonical_rows_by_ids(org, [namespace], ids, scope=request_scope())
    return {r.canonical_id: r.memory_key for r in rows}
