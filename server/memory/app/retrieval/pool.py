"""The fused pool's last steps: folding memory.set chunks onto their parent
fact, the tag-scoped recency backfill and the recency re-rank, and the
chunk-share cap and floor on the window.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Iterable, Mapping, Sequence
from dataclasses import replace
from typing import Any, NamedTuple

from server.core import label_scope, pg
from server.core.ch import pool_has_room, stops_when_cut
from server.core.ch_params import fitting
from server.core.hashing import hash_text, sha256_value
from server.core.repo_base import query_all_sliced
from server.memory.app.retrieval.side_legs import exclude_pooled
from server.memory.app.set_chunks import set_chunk_identities
from server.memory.domain.context_block import hit_date_key
from server.memory.domain.provenance import copied_of
from server.memory.domain.search_parsing import _iso_date
from server.memory.domain.search_sql import (
    _build_where,
    hard_tag_filter,
    label_of,
    names_key_sql,
    names_sql,
)
from server.memory.domain.search_types import (
    SHARED_AGENT,
    ChunkRef,
    RowIdentity,
    RowKey,
    SearchHit,
    SearchQuery,
    _CHClient,
    hit_sort_key,
    row_identity,
    row_key_of,
    row_namespace,
)
from server.memory.domain.set_chunk_session import SESSION_PREFIX
from server.memory.store import pg_memory
from server.memory.store import shared as shared_store
from server.memory.store.reads import hold_figures_at_keys
from server.memory.store.rows import parse_memory_value
from server.observability import degradations
from server.settings import settings

log = logging.getLogger("server.memory.app.retrieval")


async def _recency_backfill(
    ch: _CHClient, q: SearchQuery, hits: list[SearchHit]
) -> list[SearchHit]:
    """On a recency-intent read that a hard tag
    scopes and a pool weight orders, the newest `top_k` rows in scope join
    the pool before the re-rank. "What did the latest run of X find?" over a
    workflow with nine thousand runs has cosine neighbours that are recent
    rows, not the newest — the re-rank can only order what the legs
    fetched, so the newest run never reaches it. The scope is the subject here, so the newest rows in
    it are candidates by construction; without a hard tag the read is left
    alone. Rows already in the pool are excluded, up to one form field of them; the new
    rows enter at the pool's lowest rank score — in scope, so as good as the weakest candidate
    — and win only through the recency boost. Fail-open."""
    weight = float(q.recency_pool_weight)
    if not (q.recency_intent and weight > 0.0 and int(q.top_k) > 0):
        return hits
    hard = hard_tag_filter(q)
    if hard is None or not hard.tags:  # excluded tags alone scope nothing
        return hits
    where, params = _build_where(q)
    exclude_pooled(where, params, hits)
    params["newest_limit"] = int(q.top_k)
    sql = f"""
        SELECT
            e.memory_key       AS memory_key,
            e.memory_type      AS memory_type,
            e.content_excerpt  AS content_excerpt,
            cosineDistance(e.embedding, {{q:Array(Float32)}}) AS distance,
            toString(coalesce(e.temporal_anchor, toDateTime(0))) AS temporal_anchor,
            e.temporal_confidence AS temporal_confidence,
            toString(coalesce(e.valid_at, toDateTime(0))) AS valid_at,
            toString(e.created_at) AS created_at,
            ifNull(e.source_resource_id, '') AS source_resource_id,
            e.source_class AS source_class,
            e.verified AS verified,
            e.status AS status,
            e.agent AS agent,
            e.user_id AS user_id,
            e.session_id AS session_id,
            e.namespace AS namespace,
            e.version AS version,
            e.content_sha256 AS content_sha256,
            e.tags AS tags
        FROM loom.memory_embeddings AS e FINAL
        WHERE {" AND ".join(where)}
        -- rows that tie are taken in row order
        ORDER BY coalesce(e.valid_at, e.temporal_anchor, e.created_at) DESC,
                 e.memory_key ASC, e.agent, e.user_id, e.session_id
        LIMIT {{newest_limit:UInt32}}
    """
    try:
        rows = await ch.query_all(sql, params=params)
    except Exception as e:  # noqa: BLE001 — an additive leg fails open
        degradations.partial("memory.search", "recency_backfill_dropped", e)
        log.warning("recency backfill failed (fail-open): %s", e)
        return hits
    floor = min((float(h.rank_score or 0.0) for h in hits), default=0.0)
    out: list[SearchHit] = []
    for r in rows:
        out.append(
            SearchHit(
                memory_key=str(r["memory_key"]),
                memory_type=str(r["memory_type"]),
                content_excerpt=str(r["content_excerpt"]),
                distance=float(r["distance"]),
                rank_score=floor,
                temporal_anchor=_iso_date(str(r.get("temporal_anchor", ""))),
                temporal_confidence=float(r.get("temporal_confidence") or 0.0),
                valid_at=_iso_date(str(r.get("valid_at", ""))),
                created_at=str(r.get("created_at") or ""),
                source="fact",
                source_resource_id=str(r.get("source_resource_id") or ""),
                source_class=str(r.get("source_class") or ""),
                verified=bool(int(r.get("verified") or 0)),
                status=str(r.get("status") or ""),
                session_id=str(r.get("session_id") or ""),
                identity=row_identity(r),
                row_namespace=row_namespace(r),
                version=int(r.get("version") or 0),
                content_sha256=hash_text(r.get("content_sha256")),
                tags=[str(t) for t in (r.get("tags") or []) if t],
                score_components={"recency_backfill": 1.0, "rank_score": float(floor)},
            )
        )
    return hits + out


_SET_CHUNK_PREFIX = f"chunk:{SESSION_PREFIX}"


def _is_set_chunk(h: Any) -> bool:
    return (
        (getattr(h, "source", "") or "") == "chunk"
        and bool(getattr(h, "parent_memory_key", "") or "")
        and str(getattr(h, "memory_key", "") or "").startswith(_SET_CHUNK_PREFIX)
    )


def _folded_fields(row: SearchHit, chunk: SearchHit, *, shared: bool) -> dict[str, Any]:
    """The fields a row takes when a chunk of its value folds onto it: one more folded
    chunk and, when the chunk out-scored it, the chunk's score, distance and passage, and
    under shared scope, when the passage was copied, the stricter class of the two and the
    probation flag."""
    components = dict(row.score_components or {})
    components["folded_chunks"] = float(components.get("folded_chunks", 0.0)) + 1.0
    if float(chunk.rank_score or 0.0) <= float(row.rank_score or 0.0):
        return {"score_components": components}
    components["folded_lift"] = 1.0
    lifted = {
        "score_components": components,
        "rank_score": float(chunk.rank_score),
        "distance": min(float(row.distance), float(chunk.distance)),
        "content_excerpt": chunk.content_excerpt or row.content_excerpt,
        # The passage is the chunk's: so is what the Postgres authority checks it by.
        "chunk": _chunk_of(chunk),
    }
    # A chunk names only a copied class, '' for Loom's own text: the row keeps its own
    # unless the passage was copied.
    if shared and chunk.source_class:
        lifted["source_class"] = copied_of(row.source_class, chunk.source_class)
        lifted["repeats_unattested_external"] = bool(chunk.repeats_unattested_external) or (
            row.source_class == "external" and not row.verified
        )
    return lifted


class SetChunkRow(NamedTuple):
    """The row a memory.set chunk was cut from, its vector's version, tags, class and
    whether an attestation binds its text."""

    identity: RowIdentity
    version: int
    tags: tuple[str, ...]
    source_class: str
    verified: bool
    content_sha256: str = ""
    memory_type: str = ""


class ChunkId(NamedTuple):
    """A pooled set chunk: its writer, its parent key, its own index and hash, and the
    namespace it is stored in, its row's."""

    agent: str
    user_id: str
    memory_key: str
    chunk_index: int
    sha: str
    namespace: str


def fold_set_chunks(
    hits: list[SearchHit], rows: Mapping[ChunkId, SetChunkRow], *, shared: bool = False
) -> list[SearchHit]:
    """Fold each passage onto the fact whose current value contains it.
    Only rows found by the scoped read can supply a hit. A shared key has
    one promoted row. A private key can name several writers or sessions, and one
    identity a row in the namespace and another in its shadow (a person's kept version
    beside the shared one): a passage folds onto the row stored where it is."""

    def place(where: str, who: RowIdentity | None, key: str) -> tuple[str, ...]:
        return (key,) if shared or who is None else (where, *who, key)

    if not hits or not any(_is_set_chunk(h) for h in hits):
        return hits
    out = [h for h in hits if not _is_set_chunk(h)]
    at: dict[tuple[str, ...], int] = {}
    for pos, h in enumerate(out):
        if h.source != "chunk":
            at.setdefault(place(h.row_namespace, h.identity, h.memory_key), pos)
    for h in hits:
        if not _is_set_chunk(h) or (cid := _chunk_id(h)) is None or (row := rows.get(cid)) is None:
            continue
        target = place(cid.namespace, row.identity, str(h.parent_memory_key))
        if target in at:
            parent = out[at[target]]
            # The fact leg and the passage read can straddle a promotion.
            if shared and (
                (parent.content_sha256 and parent.content_sha256 != row.content_sha256)
                or (row.memory_type and parent.memory_type != row.memory_type)
            ):
                continue
            out[at[target]] = replace(parent, **_folded_fields(parent, h, shared=shared))
            continue
        index = _chunk_index(h)
        _, _, session = row.identity
        converted = replace(
            h,
            memory_key=str(h.parent_memory_key),
            source="fact",
            parent_memory_key="",
            identity=row.identity,
            session_id=session,
            version=row.version,
            tags=list(row.tags),
            content_sha256=row.content_sha256,
            memory_type=row.memory_type if shared and row.memory_type else h.memory_type,
            chunk_parent_type=row.memory_type,
            source_class=row.source_class,
            verified=row.verified and not shared,
            repeats_unattested_external=None,
            chunk=_chunk_of(h),
            score_components={
                **dict(h.score_components or {}),
                "folded_chunks": 1.0,
                "folded_from_chunk": float(index) if index is not None else -1.0,
                # the score is the chunk's: no fact-only boost may be added
                # downstream (asserted tie-break) — the chunk never had it
                "folded_lift": 1.0,
            },
        )
        if shared and h.source_class:
            converted = replace(
                converted,
                source_class=copied_of(row.source_class, h.source_class),
                repeats_unattested_external=bool(h.repeats_unattested_external)
                or (row.source_class == "external" and not row.verified),
            )
        at[target] = len(out)
        out.append(converted)
    out.sort(key=hit_sort_key)
    return out


def _chunk_index(h: SearchHit) -> int | None:
    # `chunk:memory.set:<key>:<index>`
    index = str(h.memory_key).rpartition(":")[2]
    return int(index) if index.isdigit() else None


def _chunk_of(h: SearchHit) -> ChunkRef | None:
    cid = _chunk_id(h)
    return None if cid is None else (cid.agent, cid.user_id, cid.chunk_index, cid.sha)


def _chunk_id(h: SearchHit) -> ChunkId | None:
    index = _chunk_index(h)
    if h.identity is None or index is None:
        return None
    return ChunkId(
        h.identity[0],
        h.identity[1],
        str(h.parent_memory_key),
        index,
        h.chunk_sha256,
        h.row_namespace,
    )


type WriterKey = tuple[str, str, str]  # a memory.set row's agent, user and key


class SetRows(NamedTuple):
    """The served rows with the newest vectors of some writer keys, and the rows' current
    values (`read_set_rows`)."""

    taken: frozenset[WriterKey]  # the writer keys the read took
    served: list[dict[str, Any]]  # newest first
    values: dict[RowKey, tuple[str, str]]


def set_chunk_keys(rows: Iterable[Mapping[str, Any]]) -> set[WriterKey]:
    """The writer key of each memory.set chunk among the chunk leg's stage 1 rows."""
    return {
        (str(r["agent"]), str(r["user_id"]), str(r["parent_memory_key"]))
        for r in rows
        if r.get("parent_memory_key") and str(r["session_id"]).startswith(SESSION_PREFIX)
    }


class SetRowsAhead:
    """The read of the rows behind the set chunks among the chunk leg's stage 1 candidates,
    started there so it runs beside stage 2 (`start`), for the fold of a private-scope pool
    to take up (`_set_chunk_rows`). It is a task of the search, so its statements keep the
    search's blocks and scan account, as the legs' do. `close` stops a read nobody took up,
    in ClickHouse too: its statements are sent read-only."""

    def __init__(self) -> None:
        self.task: asyncio.Task[SetRows] | None = None

    def start(self, ch: _CHClient, q: SearchQuery, candidates: Iterable[Mapping[str, Any]]) -> None:
        if q.scope != "private":
            return
        keys = set_chunk_keys(candidates)
        # Work beside the legs takes free room or none: with fewer than two free ClickHouse
        # slots (the read's and the one stage 2 takes next), or under Postgres no free
        # connection for the heads, the fold reads after the legs.
        if keys and pool_has_room(2) and (not pg.enabled() or pg.pool_has_room(1)):
            with stops_when_cut():
                self.task = asyncio.create_task(read_set_rows(ch, q, keys))

    async def close(self) -> None:
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)


async def read_set_rows(ch: _CHClient, q: SearchQuery, keys: Iterable[WriterKey]) -> SetRows:
    """Of each writer key's served rows, those with the newest vectors
    (`memory_search_set_chunk_rows` of them; a status change re-writes a vector too), and
    their current values. A row is the one stored in its namespace, so a person's kept
    version in the shadow and the shared row of its identity in the namespace are two. The
    keys past one form field are left out of the read and of its `taken`. A failed read
    raises."""
    # served whatever its vector: a row whose embedding is still pending has its chunks
    where, params = _build_where(q, ranked=False)
    taken = fitting(sorted(set(keys)))
    params["set_rows"] = taken
    params["per_key"] = int(settings.memory_search_set_chunk_rows)
    # the names prune; the namespace condition in `where` decides each row's newest version
    names = names_key_sql(q, params)
    served = await ch.query_all(
        f"""
        SELECT e.namespace AS namespace, e.agent AS agent, e.user_id AS user_id,
               e.session_id AS session_id, e.memory_key AS memory_key,
               max(e.version) AS version,
               argMax(e.tags, e.version) AS tags,
               argMax(e.source_class, e.version) AS source_class,
               argMax(e.verified, e.version) AS verified,
               argMax(e.memory_type, e.version) AS memory_type,
               argMax(e.content_sha256, e.version) AS content_sha256
        FROM loom.memory_embeddings AS e FINAL
        WHERE e.org = {{org:String}}
          AND {names}
          AND (e.agent, e.user_id, e.memory_key)
              IN {{set_rows:Array(Tuple(String, String, String))}}
        GROUP BY e.namespace, e.agent, e.user_id, e.session_id, e.memory_key
        HAVING argMax({" AND ".join(where)}, e.version)
        ORDER BY version DESC, namespace, agent, user_id, session_id  -- ties keep one order
        LIMIT {{per_key:UInt32}} BY agent, user_id, memory_key
        """,
        params=params,
    )
    return SetRows(frozenset(taken), served, await _row_values(ch, q, served))


async def _set_chunk_rows(
    ch: _CHClient,
    q: SearchQuery,
    hits: list[SearchHit],
    set_rows: Awaitable[SetRows] | None = None,
) -> dict[ChunkId, SetChunkRow]:
    """The served row each pooled set chunk was cut from: of the writer's served rows of the
    key with the newest vectors (`read_set_rows`), the first whose current value cuts that
    chunk (`set_chunk_identities`). The rows come from `set_rows`, the read stage 1 of the
    chunk leg started, and from a read after the legs of the writer keys it did not take,
    every key when it failed. Under private scope a chunk is named only by the row stored
    in its namespace, where a row's chunks are stored with it: the row of its identity
    under the other name (a person's kept version beside the shared one) names none of
    them. A chunk none of them cuts, or whose key that read failed to take, names none.
    Two writers whose values cut one chunk share its `memory_chunks` row, stamped with the
    last of them. Under shared scope only the current promoted copy can name a row, even
    when its source has a different key."""
    pooled = {c for h in hits if _is_set_chunk(h) and (c := _chunk_id(h)) is not None}
    if not pooled:
        return {}
    by_key: dict[WriterKey, list[ChunkId]] = {}
    for c in pooled:
        writer = (SHARED_AGENT, "-") if q.scope == "shared" else (c.agent, c.user_id)
        by_key.setdefault((*writer, c.memory_key), []).append(c)
    reads: list[SetRows] = []
    if set_rows is not None:
        try:
            reads.append(await set_rows)
        except Exception as e:  # noqa: BLE001 — the read after the legs takes its keys
            log.warning("set chunk rows read beside stage 2 failed; read again: %s", e)
    left = by_key.keys() - {k for read in reads for k in read.taken}
    if left:
        try:
            reads.append(await read_set_rows(ch, q, left))
        except Exception as e:  # noqa: BLE001 — naming a chunk's row never fails a search
            degradations.partial("memory.search", "set_chunks_dropped", e)
            log.warning("set chunk rows read failed; their set chunks are dropped: %s", e)
    out: dict[ChunkId, SetChunkRow] = {}
    # rows of a key written in many sessions often hold one value: chunk it once
    cuts_of: dict[tuple[str, str, str], tuple[frozenset[tuple[int, str]], str]] = {}
    for read in reads:
        for r in read.served:  # newest first: the first row whose value cuts a chunk names it
            row = row_key_of(q.namespace, r)
            chunks = by_key.get((row.agent, row.user_id, row.memory_key))
            if not chunks or row not in read.values:
                continue
            text, memory_type = read.values[row]
            # the key changes the excerpt's room, so the cut is per key too
            cut_key = (text, memory_type, row.memory_key)
            if cut_key not in cuts_of:
                # A later page may ask for the whole value. Its other
                # passages can change while this chunk stays the same.
                value = parse_memory_value(text)
                cuts_of[cut_key] = (
                    set_chunk_identities(value, memory_type, row.memory_key),
                    sha256_value(value),
                )
            cuts, digest = cuts_of[cut_key]
            if q.scope == "shared" and (
                memory_type != r["memory_type"] or digest != hash_text(r["content_sha256"])
            ):
                continue
            for c in chunks:
                stored = q.scope == "shared" or c.namespace == row.namespace
                if stored and (c.chunk_index, c.sha) in cuts:
                    out.setdefault(
                        c,
                        SetChunkRow(
                            (row.agent, row.user_id, row.session_id),
                            int(r["version"]),
                            tuple(r["tags"]),
                            str(r.get("source_class") or ""),
                            bool(int(r.get("verified") or 0)),
                            digest,
                            memory_type,
                        ),
                    )
    return out


def _promoted_under_own_key(q: SearchQuery, key: str, copy: dict[str, Any]) -> bool:
    # A writer or session can contain slashes. With a known key, only
    # the two separators between agent, user and session need checking.
    entries = copy.get("promoted_from")
    if not entries or not key or not isinstance(entry := entries[0], str):
        return False
    prefix, suffix = f"{q.org}/{q.namespace}/", f"/{key}"
    return (
        entry.startswith(prefix)
        and entry.endswith(suffix)
        and entry.count("/", len(prefix), -len(suffix)) >= 2
    )


async def _row_values(
    ch: _CHClient, q: SearchQuery, rows: list[dict[str, Any]]
) -> dict[RowKey, tuple[str, str]]:
    """The current stored value text and memory_type of each live row the read's
    namespace condition admits, read by `loom.memory`'s sort key a form field at a time;
    under Postgres from the rows' heads, each tested by `label_scope.admits` after the read,
    so the scope decides the request's store figures first (`reads.hold_figures_at_keys`).
    Each value is keyed by its stored row (`row_key_of`: a row that names no namespace is
    in the read's), as `_set_chunk_rows` looks it up, so a person's kept version in the
    shadow and the shared row of its identity in the namespace each take their own."""
    if q.scope == "shared":
        copies = await shared_store.live_copies(
            q.org, q.namespace, [r["memory_key"] for r in rows], ch=ch
        )
        return {
            row_key_of(q.namespace, r): (str(copy["value"]), str(copy["memory_type"]))
            for r in rows
            if (copy := copies.get(r["memory_key"]))
            and _promoted_under_own_key(q, r["memory_key"], copy)
        }
    keys = sorted({row_key_of(q.namespace, r) for r in rows})
    if pg.enabled():
        label = label_of(q)
        wanted = [(q.org, *k) for k in keys]
        await hold_figures_at_keys(wanted, label)
        heads = await pg_memory.heads_by_keys(wanted)
        return {
            RowKey(ns, agent, user_id, session_id, key): (str(h["value"]), str(h["memory_type"]))
            for (_org, ns, agent, user_id, session_id, key), h in heads.items()
            if label_scope.admits(h, label, table="loom.memory")
        }
    params: dict[str, Any] = {"org": q.org, "rows": keys}
    sql = f"""
        SELECT namespace, agent, user_id, session_id, memory_key, memory_type, value
        FROM loom.memory FINAL
        WHERE org = {{org:String}}
          AND {names_sql(q, params, alias="", table="loom.memory")}
          AND (namespace, agent, user_id, session_id, memory_key)
              IN {{rows:Array(Tuple(String, String, String, String, String))}}
          AND tombstoned_at IS NULL
    """
    found = await query_all_sliced(ch, sql, params, "rows")
    return {row_key_of(q.namespace, r): (str(r["value"]), str(r["memory_type"])) for r in found}


async def _finish_pool(
    ch: _CHClient,
    hits: list[SearchHit],
    q: SearchQuery,
    set_rows: Awaitable[SetRows] | None = None,
) -> list[SearchHit]:
    """The fused pool's last steps, once per namespace. Its memory.set chunks fold onto
    the rows `_set_chunk_rows` names. For private scope, these can come from `set_rows`,
    the read the chunk leg started (`SetRowsAhead`), and from a read after the legs of the
    keys it did not take. Then the newest rows in a tag-scoped recency read join the pool
    (`_recency_backfill`), the recency pool re-rank runs when the query carries a recency
    cue and the namespace (or request) set a weight — the SQL term 0.25/(1+age_years) tips
    ties between days, not months — and then the chunk share cap and floor and the window
    cut. No LLM rerank here: it runs once, in the handler, on the cross-namespace pool."""
    rows = await _set_chunk_rows(ch, q, hits, set_rows)
    hits = fold_set_chunks(hits, rows, shared=q.scope == "shared")
    hits = await _recency_backfill(ch, q, hits)
    if q.recency_intent and float(q.recency_pool_weight) > 0.0:
        hits = rerank_by_recency_pool(hits, weight=float(q.recency_pool_weight))
    # The request's (or namespace's) chunk share cap; unset = no cap.
    share = 1.0 if q.chunk_max_share is None else float(q.chunk_max_share)
    hits = cap_chunk_share(hits, int(q.top_k), share)
    hits = floor_chunk_share(
        hits,
        int(q.top_k),
        effective_chunk_floor(float(settings.memory_search_chunk_min_share), share),
    )
    return hits[: int(q.top_k)]


def effective_chunk_floor(min_share: float, max_share: float) -> float:
    """The chunk floor a window honours: the deployment floor,
    never above the cap the request or namespace set (`chunk_max_share`). A
    floor applied after the cap would promote chunks back into a window the
    caller had capped at zero, so `chunk_max_share=0` would not be a fact-only
    read."""
    return max(0.0, min(float(min_share), float(max_share)))


def recency_pool_scores(hits: Sequence[Any], *, weight: float) -> list[float]:
    """Rank-relative recency over one pool, one boost per
    input position. The newest dated hit gains `weight`, each older date
    half of the one before it; hits sharing a date share a rank; an undated
    hit gains nothing. A pool with fewer than two dated hits has no order
    to express and gains nothing. Pure."""
    dated = [(i, hit_date_key(h)) for i, h in enumerate(hits)]
    dated = [(i, d) for i, d in dated if d]
    distinct = sorted({d for _i, d in dated}, reverse=True)
    if weight <= 0.0 or len(distinct) < 2:
        return [0.0] * len(hits)
    # Geometric by date rank: the newest date gains `weight`, the next half of
    # it, and so on. A linear form gives
    # adjacent dates 0.3/19 = 0.016 apart on a twenty-date pool — under the
    # rank-fusion spread — so the newest run can lose to an older row by 0.008.
    rank_of = {d: r for r, d in enumerate(distinct)}
    boost = {i: weight * (0.5 ** rank_of[d]) for i, d in dated}
    return [boost.get(i, 0.0) for i in range(len(hits))]


def rerank_by_recency_pool(hits: list[SearchHit], *, weight: float) -> list[SearchHit]:
    """The pool with `recency_pool_scores` folded into `rank_score` (kept on
    `score_components["recency_pool"]`) and re-sorted by the one ordering.
    Distances are untouched."""
    boosts = recency_pool_scores(hits, weight=weight)
    if not any(boosts):
        return hits
    out: list[SearchHit] = []
    for h, b in zip(hits, boosts, strict=True):
        if b <= 0.0:
            out.append(h)
            continue
        out.append(
            replace(
                h,
                rank_score=float(h.rank_score or 0.0) + b,
                score_components={**h.score_components, "recency_pool": float(b)},
            )
        )
    out.sort(key=hit_sort_key)
    return out


def floor_chunk_share(hits: list[SearchHit], top_k: int, min_share: float) -> list[SearchHit]:
    """The mirror of `cap_chunk_share` — verbatim-chunk hits
    keep at least `min_share` of the first `top_k` slots when the pool has
    that many chunks. The best-ranked chunks beyond the window move up and
    displace the lowest-ranked non-chunk rows, which follow after the window
    so a larger `top_k` still reaches them. Order inside each group is kept.
    `min_share <= 0` is a no-op; a pool with too few chunks keeps them all."""
    if min_share <= 0.0 or top_k <= 0 or not hits:
        return hits

    def _is_chunk(h: SearchHit) -> bool:
        # A parent that a memory.set chunk folded onto IS the passage match
        # the floor exists to keep; it keeps the chunk's seat. Without this
        # the floor would promote long lessons through their chunks.
        return (
            (getattr(h, "source", "") or "") == "chunk"
            or str(h.memory_key).startswith("chunk:")
            or float((getattr(h, "score_components", None) or {}).get("folded_chunks", 0.0)) > 0.0
        )

    window = list(hits[:top_k])
    rest = list(hits[top_k:])
    have = sum(1 for h in window if _is_chunk(h))
    need = min(int(top_k * min_share), have + sum(1 for h in rest if _is_chunk(h))) - have
    if need <= 0:
        return hits
    promote: list[SearchHit] = []
    kept_rest: list[SearchHit] = []
    for h in rest:
        if len(promote) < need and _is_chunk(h):
            promote.append(h)
        else:
            kept_rest.append(h)
    # Displace the lowest-ranked non-chunk rows of the window (they sit last).
    displaced: list[SearchHit] = []
    for h in reversed(window):
        if len(displaced) >= len(promote):
            break
        if not _is_chunk(h):
            displaced.append(h)
    keep_ids = {id(h) for h in displaced}
    new_window = [h for h in window if id(h) not in keep_ids] + promote
    return new_window + list(reversed(displaced)) + kept_rest


def cap_chunk_share(hits: list[SearchHit], top_k: int, max_share: float) -> list[SearchHit]:
    """Keep the sorted order, but let verbatim-chunk hits take
    at most `max_share` of the first `top_k` slots while non-chunk hits
    remain to fill them; the displaced chunks follow after the window so a
    larger `top_k` or a page still reaches them. `max_share >= 1.0` is a
    no-op; a window with no other hits stays all chunks — except at zero:
    `max_share <= 0` is the caller saying "facts only" (a namespace whose
    values are one-line facts),
    and a fact-only read that hands back one chunk id because nothing else
    matched is the defect it was set to avoid. Zero drops chunks outright and
    may return fewer than `top_k` rows."""
    if top_k <= 0 or not hits:
        return hits
    if max_share <= 0.0:
        return [
            h
            for h in hits
            if not (
                (getattr(h, "source", "") or "") == "chunk"
                or str(h.memory_key).startswith("chunk:")
            )
        ]
    if max_share >= 1.0:
        return hits
    allowed = int(top_k * max_share)
    window: list[SearchHit] = []
    deferred: list[SearchHit] = []
    rest_iter = iter(hits)
    chunks_in = 0
    for h in rest_iter:
        if len(window) >= top_k:
            deferred.append(h)
            continue
        is_chunk = (getattr(h, "source", "") or "") == "chunk" or str(h.memory_key).startswith(
            "chunk:"
        )
        if is_chunk and chunks_in >= allowed:
            deferred.append(h)
            continue
        if is_chunk:
            chunks_in += 1
        window.append(h)
    if len(window) < top_k and deferred:
        # Not enough non-chunk hits to fill the window: chunks fill the rest.
        need = top_k - len(window)
        window.extend(deferred[:need])
        deferred = deferred[need:]
    return window + deferred


def chunk_share(hits: list[Any], top_k: int) -> float:
    """Share of the first `top_k` hits that are verbatim chunks (ledger
    reading `out_chunk_share`)."""
    win = list(hits)[: max(1, int(top_k))]
    if not win:
        return 0.0
    n = sum(
        1
        for h in win
        if (getattr(h, "source", "") or "") == "chunk"
        or str(getattr(h, "memory_key", "")).startswith("chunk:")
    )
    return round(n / len(win), 2)
