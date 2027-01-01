"""Duplicate and supersession reads over loom.memory — clusters, pairs,
orphans, canonicals and successors — and the in-place duplicate-tag clear.
Under Postgres the canonicals, successors and live ids a read names come from the heads
(`loom.memory_current`), each read filtered as its ClickHouse statement is. Every read a
request makes leaves out the rows its label scope does not admit (`label_scope`): a read of
the rows a search pooled, or of the ids they name, scopes each namespace by its target
(`naming.target_of`), as a read by id does, and the others scope the namespace they list.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.core import ch_params, final_reads, label_scope, pg, request_work
from server.core.hashing import hash_text
from server.core.naming import target_of
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.identity.domain.read_scope import ReadFilters, scope_and
from server.memory.domain.lock import locked_predicate
from server.memory.domain.protection import protected_sql
from server.memory.domain.search_types import RowKey
from server.memory.domain.temporal_sql import DUPLICATE_SQL
from server.memory.store import pg_memory
from server.memory.store.embeddings import mirror_status_to_embeddings
from server.memory.store.lifecycle import insert_versions_over_heads
from server.memory.store.reads import heads_by_ids_for_write, statuses_by_ids
from server.memory.store.rows import (
    IdentityKey,
    MemoryRow,
    build_memory_version_row,
    identity_key,
    version_over,
)


def _s(row: Mapping[str, Any], name: str) -> str:
    return str(row.get(name) or "")


@dataclass(frozen=True, slots=True)
class OrphanDuplicate:
    """A live `duplicate` head whose canonical is gone, or one of a ring
    (`find_orphan_duplicates`)."""

    memory_id: str
    memory_key: str
    agent: str
    user_id: str
    session_id: str

    @classmethod
    def from_row(cls, r: Mapping[str, Any]) -> OrphanDuplicate:
        return cls(
            memory_id=_s(r, "memory_id"),
            memory_key=_s(r, "memory_key"),
            agent=_s(r, "agent"),
            user_id=_s(r, "user_id"),
            session_id=_s(r, "session_id"),
        )


@dataclass(frozen=True, slots=True)
class DuplicateRef:
    """The identity and version behind a comparison, with no memory text."""

    memory_id: str
    identity: IdentityKey
    created_at: datetime | None
    version: int
    held: bool = False

    @property
    def agent(self) -> str:
        return self.identity[2]

    @property
    def memory_key(self) -> str:
        return self.identity[-1]

    @classmethod
    def from_row(cls, r: Mapping[str, Any]) -> DuplicateRef:
        return cls(
            memory_id=_s(r, "mid"),
            identity=identity_key(r),
            created_at=r.get("created_at"),
            version=int(r["version"]),
            held=bool(r.get("held")),
        )


@dataclass(frozen=True, slots=True)
class DuplicateCluster:
    """One original ID and the copies that name it."""

    canonical_id: str
    dup_count: int
    dups: tuple[DuplicateRef, ...]
    held: bool = False

    @classmethod
    def from_row(cls, r: Mapping[str, Any]) -> DuplicateCluster:
        return cls(
            canonical_id=_s(r, "canonical_id"),
            dup_count=int(r.get("dup_count") or 0),
            held=bool(r.get("held")),
            dups=tuple(
                DuplicateRef(str(mid), identity, at, int(version))
                for mid, identity, at, version in (r.get("dups") or [])
            ),
        )


@dataclass(frozen=True, slots=True)
class DuplicateStatus:
    """A pooled row's live status, and the canonical it names when it is a duplicate."""

    namespace: str
    agent: str
    user_id: str
    session_id: str
    memory_key: str
    status: str
    canonical_id: str

    @classmethod
    def from_row(cls, r: Mapping[str, Any]) -> DuplicateStatus:
        return cls(
            namespace=_s(r, "namespace"),
            agent=_s(r, "agent"),
            user_id=_s(r, "user_id"),
            session_id=_s(r, "session_id"),
            memory_key=_s(r, "memory_key"),
            status=_s(r, "row_status"),
            canonical_id=_s(r, "canonical_id"),
        )


@dataclass(frozen=True, slots=True)
class CanonicalRow:
    """The live active row behind a `duplicate_of` id, with its attestation columns."""

    namespace: str
    canonical_id: str
    memory_key: str
    memory_type: str
    value: Any
    tags: tuple[str, ...]
    version: int
    session_id: str
    user_id: str
    source_class: str
    created_at: str
    valid_at: str
    agent: str = ""
    sensitivity: str = ""
    content_sha256: str = ""
    verified_by: str = ""
    verified_sha256: str = ""
    run_id: str = "-"
    temporal_anchor: str = ""
    temporal_confidence: float = 0.0
    source_resource_id: str = ""
    entities: tuple[str, ...] = ()
    expires_at: datetime | None = None
    valid_to: datetime | None = None

    @classmethod
    def from_row(cls, r: Mapping[str, Any]) -> CanonicalRow:
        return cls(
            namespace=_s(r, "namespace"),
            canonical_id=_s(r, "canonical_id"),
            memory_key=_s(r, "memory_key"),
            memory_type=_s(r, "memory_type"),
            value=r.get("value"),
            tags=tuple(str(t) for t in (r.get("tags") or []) if t),
            version=int(r.get("version") or 0),
            session_id=_s(r, "session_id"),
            user_id=_s(r, "user_id"),
            source_class=_s(r, "source_class"),
            created_at=_s(r, "created_at"),
            valid_at=_s(r, "valid_at"),
            agent=_s(r, "agent"),
            sensitivity=_s(r, "sensitivity"),
            content_sha256=hash_text(r.get("content_sha256")),
            verified_by=_s(r, "verified_by"),
            verified_sha256=hash_text(r.get("verified_sha256")),
            run_id=_s(r, "run_id") or "-",
            temporal_anchor=_s(r, "temporal_anchor"),
            temporal_confidence=float(r.get("temporal_confidence") or 0.0),
            source_resource_id=_s(r, "source_resource_id"),
            entities=tuple(str(e) for e in (r.get("entities") or []) if e),
            expires_at=r.get("expires_at"),
            valid_to=r.get("valid_to"),
        )


@dataclass(frozen=True, slots=True)
class SupersededSuccessor:
    """A superseded key's successor id, the successor's key when it is still
    live ('' otherwise), whether the request may read the successor's newest version,
    deleted or not (`successor_read`), and when the row was retired."""

    namespace: str
    agent: str
    user_id: str
    session_id: str
    memory_key: str
    superseded_by: str
    successor_key: str
    superseded_at: str
    successor_read: bool = False

    @classmethod
    def from_row(cls, r: Mapping[str, Any]) -> SupersededSuccessor:
        return cls(
            namespace=_s(r, "namespace"),
            agent=_s(r, "agent"),
            user_id=_s(r, "user_id"),
            session_id=_s(r, "session_id"),
            memory_key=_s(r, "memory_key"),
            superseded_by=_s(r, "superseded_by"),
            successor_key=_s(r, "successor_key"),
            superseded_at=_s(r, "superseded_at"),
            successor_read=bool(r.get("successor_read")),
        )


@dataclass(frozen=True, slots=True)
class DuplicatePair:
    """A live duplicate row, the name it is stored under (a labelled row's is the derived
    shadow's), the identity it was written under, its label columns
    (`label_scope.DEPENDENT_COLUMNS`, which its search documents copy), and the canonical
    id it names."""

    memory_id: str
    namespace: str
    memory_key: str
    agent: str
    user_id: str
    session_id: str
    duplicate_of: str
    label_set_id: int
    reach_removed: tuple[str, ...]

    @classmethod
    def from_row(cls, r: Mapping[str, Any]) -> DuplicatePair:
        return cls(
            memory_id=_s(r, "memory_id"),
            namespace=_s(r, "namespace"),
            memory_key=_s(r, "memory_key"),
            agent=_s(r, "agent"),
            user_id=_s(r, "user_id"),
            session_id=_s(r, "session_id"),
            duplicate_of=_s(r, "duplicate_of"),
            label_set_id=int(r.get("label_set_id") or 0),
            reach_removed=tuple(str(e) for e in r.get("reach_removed") or ()),
        )


async def chained_duplicates(
    org: str, label: label_scope.LabelScope, *, ch: _CHClient | None = None
) -> dict[str, str]:
    """The live duplicates `label` admits whose canonical is itself one, each memory_id with
    its `duplicate_of`: the links `dedup.duplicate_rings` follows. A report of the
    namespace's rows, so no version an open publication request lets in
    (`label_scope.without_requested`)."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org}
    in_label = label_scope.namespaces_sql(
        label_scope.without_requested(label), params, table="loom.memory"
    )
    live = f"""FROM loom.memory FINAL
        WHERE org = {{org:String}} AND {in_label} AND {DUPLICATE_SQL} AND tombstoned_at IS NULL"""
    rows = await ch.query_all(
        f"""
        SELECT toString(memory_id) AS mid, duplicate_of
        {live} AND duplicate_of IN (SELECT toString(memory_id) {live})
        """,
        params=params,
    )
    return {str(r["mid"]): str(r["duplicate_of"]) for r in rows}


async def find_orphan_duplicates(
    org: str,
    namespace: str,
    *,
    rings: Sequence[str],
    batch_size: int = 500,
    ch: _CHClient | None = None,
) -> list[OrphanDuplicate]:
    """Active-head rows stuck at status='duplicate' whose canonical is gone, or that are
    among `rings` (`dedup.duplicate_rings`). The rows of `rings` come first, and all of
    them come back even past `batch_size`: one left out would name a row that is served.

    A row lands status='duplicate' + duplicate_of=<peer> from
    conflicts.check_on_commit when it's a same-fact/different-words match of a
    LIVE peer (see memory/app/conflicts.py). It's kept in recall but treated as
    non-canonical, deferring to that peer. When the peer later disappears —
    duplicate_of never got set, or the pointed-at memory is now tombstoned /
    superseded — the row is an ORPHAN duplicate: there is no canonical left to
    defer to, yet nothing flips it back. This scan finds those so the caller can
    re-activate them.

    "Orphan" predicate (evaluated on the argMax latest-version HEAD per identity
    key): live (tombstoned_at IS NULL) AND status='duplicate' AND
    (duplicate_of='' OR duplicate_of is NOT the memory_id of a live active,
    conflicted or duplicate head in the same org+namespace). A duplicate whose
    duplicate_of still points at one is a REAL duplicate and is left alone: reads
    serve a conflicted canonical too, and one that is itself a duplicate (a key
    moved twice) leads on to the row that replaced both texts. When the last row
    of such a chain goes, only the row that names it is an orphan. A ring leads to
    no served row and none of its rows is gone, so its rows come in by id.

    Aggregations are kept FLAT and alias-safe:
    the freshness input is exposed as `max_version`, NOT aliased `version` —
    aliasing it `version` would make CH read the argMax(x, version) calls as
    argMax(x, max(version)), the aggregate-inside-aggregate (ILLEGAL_AGGREGATION)
    trap. The HAVING clause references the aggregate ALIASES
    (post-aggregation), so `status`/`duplicate_of`/`live` there are the argMax
    results, not bare columns. The live id set is a self-contained
    subquery over the same table (its own argMax head-collapse, same alias
    discipline — no `max(version) AS version` shadow). No FINAL: argMax gives the
    latest state and re-activation is idempotent (a re-activated row is no longer
    status='duplicate', so it's never re-found).
    """
    ch = ch or _default_client()
    in_ring, bound = ch_params.one_of("memory_id", rings, "rings")
    rows = await ch.query_all(
        f"""
        SELECT org, namespace, agent, user_id, session_id, memory_key,
               argMax(status, version)                AS status,
               argMax(duplicate_of, version)          AS duplicate_of,
               argMax(tombstoned_at IS NULL, version) AS live,
               argMax(created_at, version)            AS created_at,
               toString(argMax(memory_id, version))   AS memory_id,
               max(version)                           AS max_version
        FROM loom.memory
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
        GROUP BY org, namespace, agent, user_id, session_id, memory_key
        HAVING live = 1
           AND status = 'duplicate'
           AND (
               {in_ring}
               OR duplicate_of = ''
               OR duplicate_of NOT IN (
                   SELECT toString(argMax(memory_id, version))
                   FROM loom.memory
                   WHERE org = {{org:String}} AND namespace = {{ns:String}}
                   GROUP BY org, namespace, agent, user_id, session_id, memory_key
                   HAVING argMax(tombstoned_at IS NULL, version) = 1
                      AND argMax(status, version) IN ('active', 'conflicted', 'duplicate')
               )
           )
        ORDER BY {in_ring} DESC, org, namespace, agent, user_id, memory_key
        LIMIT {{lim:UInt32}}
        """,
        params={"org": org, "ns": namespace, "lim": max(int(batch_size), len(rings)), **bound},
    )
    return [OrphanDuplicate.from_row(r) for r in rows]


# A time limit can pass between the preview check and promotion of the last copy.
_HELD = (
    f"(pinned OR {protected_sql()} OR {locked_predicate(now='now64(3)')}"
    " OR sensitivity = 'high'"
    " OR expires_at IS NOT NULL OR valid_to IS NOT NULL)"
)


async def find_duplicate_clusters(
    org: str,
    namespace: str,
    *,
    limit: int = 50,
    ch: _CHClient | None = None,
) -> list[DuplicateCluster]:
    """List clusters of status='duplicate' rows grouped by canonical id.

    Each cluster is one canonical row plus the duplicates pointing at it.
    Ordered by duplicate count desc; bounded by `limit` clusters and 50
    duplicates per cluster in the groupArray.

    The label condition names `loom.memory`, so the caller's own duplicates of a set read
    on its own rows are listed, as the worklist's duplicate kind lists them; as a listing
    that reports on the namespace's rows, it reads no version an open publication request
    lets in. The status is no part of the sort key, so the read scans the namespace by its
    names and holds the request's store figures back by its scope
    (`request_work.withhold_store_parts_under`).
    """
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "lim": int(limit)}
    label = label_scope.without_requested(await label_scope.scope(org, [namespace]))
    await request_work.withhold_store_parts_under(org, label)
    in_label = label_scope.namespaces_sql(label, params, table="loom.memory")
    rows = await ch.query_all(
        f"""
        SELECT
            duplicate_of AS canonical_id,
            count() AS dup_count,
            -- A copy can be the destination of another move outside this page.
            max({_HELD} OR toString(memory_id) IN (
                SELECT duplicate_of FROM loom.memory FINAL
                WHERE org = {{org:String}} AND {in_label}
                  AND {DUPLICATE_SQL} AND tombstoned_at IS NULL
            )) AS held,
            groupArray(50)((memory_id, (org, namespace, agent, user_id, session_id, memory_key),
                            created_at, version)) AS dups
        FROM loom.memory FINAL
        WHERE org = {{org:String}}
          AND {in_label}
          AND {DUPLICATE_SQL}
          AND tombstoned_at IS NULL
        GROUP BY duplicate_of
        ORDER BY dup_count DESC, canonical_id ASC
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )
    return [DuplicateCluster.from_row(r) for r in rows]


async def canonical_refs(
    org: str,
    namespace: str,
    memory_ids: list[str],
    *,
    ch: _CHClient | None = None,
) -> dict[str, DuplicateRef]:
    """Display fields for a page of duplicate groups, including live, non-active
    originals a person must review individually. No memory text is needed. An id the
    namespace and its derived shadow hold at one version answers with the namespace's own
    row, whose name sorts first, as the read by id answers that tie (`reads._row_by_id`)."""
    if not memory_ids:
        return {}
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ids": memory_ids}
    in_label = await label_scope.where(
        params, org=org, targets=[namespace], table="loom.memory", requested=False
    )
    rows = await ch.query_all(
        f"""
        SELECT toString(memory_id) AS mid, org, namespace, agent, user_id, session_id,
               memory_key, created_at, version,
               ({_HELD} OR status != 'active') AS held
        FROM loom.memory FINAL
        WHERE org = {{org:String}}
          AND {in_label}
          AND memory_id IN {{ids:Array(UUID)}}
          AND tombstoned_at IS NULL
        ORDER BY version DESC, namespace
        LIMIT 1 BY memory_id
        """,
        params=params,
    )
    return {str(r["mid"]): DuplicateRef.from_row(r) for r in rows}


_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _uuid_strings(ids: list[str]) -> list[str]:
    return sorted({str(i) for i in ids if i and _UUID_RE.match(str(i))})


async def status_by_rows(
    org: str,
    rows: list[RowKey],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> list[DuplicateStatus]:
    """The live status, and the canonical a duplicate names, of each stored row
    (namespace, agent, user_id, session_id, memory_key) a search pooled.

    `loom.memory` is the truth for a row's status: older duplicates carry
    `active` on their `memory_embeddings` mirror, so the leg cannot tell
    from its own row. The pooled rows only, a slice of them per statement.

    Never with sequential consistency, even inside a read-your-writes scope
    (one opens for a namespace written moments ago): under it the statement
    fetches fresh parts from object storage on every call (p50 72 / p90 429 ms
    against 13 ms without). A row whose duplicate verdict landed a
    moment ago is served once more at worst; its own mirror row already
    carries the status.

    Only rows inside `scope` and the request's label scope are read, so another user's
    row, or one the request may not read, never names a canonical for this read. The
    condition names the writer column (`label_scope.OWN_ACTOR_COLUMNS`), so the caller's
    own rows of a set read on those rows alone, which the legs rank, are judged too.
    """
    wanted = sorted({r for r in rows if r.memory_key})
    if not wanted:
        return []
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "rows": wanted}
    in_label = await label_scope.where(
        params, org=org, targets={target_of(r.namespace) for r in wanted}, table="loom.memory"
    )
    in_scope = scope_and(scope, params)
    found = await query_all_sliced(
        ch,
        f"""
        SELECT namespace, agent, user_id, session_id, memory_key,
               toString(status) AS row_status,
               duplicate_of AS canonical_id
        FROM loom.memory FINAL
        WHERE org = {{org:String}}
          AND (namespace, agent, user_id, session_id, memory_key)
              IN {{rows:Array(Tuple(String, String, String, String, String))}}
          AND {in_label}
          AND tombstoned_at IS NULL{in_scope}
        SETTINGS select_sequential_consistency = 0
        """,
        params,
        "rows",
    )
    return [DuplicateStatus.from_row(r) for r in found]


async def canonical_rows_by_ids(
    org: str,
    namespaces: list[str],
    memory_ids: list[str],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> list[CanonicalRow]:
    """The live ACTIVE rows behind a set of `duplicate_of` ids, one per id: the canonical
    that answers for a hidden duplicate. Returns nothing for an id whose row is gone or no
    longer active, so the caller drops the duplicate without a substitute. Malformed ids are
    skipped rather than bound, and the rest are bound one form field of ids per statement. A
    canonical outside `scope` or the request's label scope is not returned: to this read it
    is gone. The caller's own row of a set read on those rows alone is inside it, by the
    writer column, as in `status_by_rows`. Each namespace is scoped by its target
    (`naming.target_of`), as a read by id scopes its row.

    The PREWHERE keeps only the keys that hold one of the ids in some version
    (`final_reads.keys_holding`), so `FINAL` merges those keys and not every granule that
    overlaps one the memory_id bloom filter keeps (the widening `final_reads.keyed_by_index`
    describes). It tests sort-key columns only: it runs before the merge, and a memory_id,
    state or label test there would drop a key's newer version and serve an older one. The
    key set and the read take one snapshot of the parts, so a key rebound meanwhile is in
    both or in neither, and the query condition cache is off: it keeps granules by part
    name, while the set's rows change."""
    ids = _uuid_strings(memory_ids)
    nss = sorted({target_of(str(n)) for n in namespaces if n})
    if not ids or not nss:
        return []
    if pg.enabled():
        heads = await pg_memory.active_heads_by_ids(org, nss, ids, scope=scope)
        return [_canonical_row(h) for h in heads]
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ids": ids}
    in_label, in_names = await label_scope.terms(params, org=org, targets=nss, table="loom.memory")
    in_scope = scope_and(scope, params)
    in_keys = final_reads.keys_holding(
        "loom.memory",
        "namespace, agent, user_id, session_id, memory_key",
        f"org = {{org:String}} AND {in_names} AND memory_id IN {{ids:Array(UUID)}}",
    )
    rows = await query_all_sliced(
        ch,
        f"""
        SELECT namespace, toString(memory_id) AS canonical_id, memory_key, memory_type,
               value, tags, entities, version, agent, session_id, user_id, run_id,
               source_class, sensitivity,
               toString(temporal_anchor) AS temporal_anchor, temporal_confidence,
               source_resource_id, expires_at, valid_to,
               content_sha256, verified_by, verified_sha256, toString(created_at) AS created_at,
               toString(coalesce(valid_at, toDateTime(0))) AS valid_at
        FROM loom.memory FINAL
        PREWHERE org = {{org:String}} AND {in_keys}
        WHERE {in_label}
          AND memory_id IN {{ids:Array(UUID)}}
          AND tombstoned_at IS NULL
          AND status = 'active'{in_scope}
        ORDER BY namespace, memory_id, version DESC
        LIMIT 1 BY namespace, memory_id
        SETTINGS select_sequential_consistency = 0, enable_shared_storage_snapshot_in_query = 1,
            use_query_condition_cache = 0
        """,
        params,
        "ids",
    )
    return [CanonicalRow.from_row(r) for r in rows]


def _canonical_row(head: Mapping[str, Any]) -> CanonicalRow:
    """A head as a `CanonicalRow`. A missing `valid_at` stays '': the substitute serves ''
    for ClickHouse's epoch too (`served_duplicates`)."""
    return CanonicalRow.from_row(
        {
            **head,
            "canonical_id": str(head["memory_id"]),
            "created_at": str(head["created_at"]),
            "valid_at": str(head["valid_at"] or ""),
        }
    )


async def read_ids_in_scope(
    org: str,
    namespaces: list[str],
    memory_ids: list[str],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> set[str]:
    """The ids among `memory_ids` whose newest row, live or deleted, is inside `scope` and
    the request's label scope (the caller's own rows by the writer column, as in
    `status_by_rows`), whatever its status: the successors a read may name by id, as a
    search names a superseded hit's (`superseded_successors`). A tombstone carries the
    label of the row it replaced, so a deleted row stays hidden from a caller who could
    not read it. Each namespace is scoped by its target (`naming.target_of`). Malformed
    ids are skipped rather than bound."""
    ids = _uuid_strings(memory_ids)
    nss = sorted({target_of(str(n)) for n in namespaces if n})
    if not ids or not nss:
        return set()
    if pg.enabled():
        return {mid for _, mid in await pg_memory.successor_heads(org, nss, ids, scope=scope)}
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ids": ids}
    in_label = await label_scope.where(params, org=org, targets=nss, table="loom.memory")
    in_scope = scope_and(scope, params)
    rows = await ch.query_all(
        f"""
        SELECT DISTINCT toString(memory_id) AS mid
        FROM loom.memory FINAL
        WHERE org = {{org:String}}
          AND {in_label}
          AND memory_id IN {{ids:Array(UUID)}}{in_scope}
        SETTINGS select_sequential_consistency = 0
        """,
        params=params,
    )
    return {str(r["mid"]) for r in rows}


async def superseded_successors(
    org: str,
    rows: list[RowKey],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> list[SupersededSuccessor]:
    """For each superseded row (namespace, agent, user_id, session_id, memory_key) a
    search pooled: its `superseded_by` id, the successor's memory_key when that row is
    still live, and the retirement instant (`invalid_at`, else the row's own `updated_at`).
    The pooled rows only, a slice of them per statement. Both the superseded row and its
    successor are read inside `scope` and the request's label scope, the caller's own rows
    by the writer column as in `status_by_rows`: a successor outside them is unnamed (''),
    and `successor_read` says whether the successor's newest version, a deleted one too,
    is inside them, so a reply names a deleted successor's id only to a caller who may
    read it.

    The successors are read keys first, as in `canonical_rows_by_ids` and with its settings:
    `FINAL` merges only the keys that hold, in any version, an id that a version of a pooled
    row names. The join then keeps only a link between two newest versions. Of a successor
    id held under two keys, the live row is joined before a deleted one, then the newest."""
    wanted = sorted({r for r in rows if r.memory_key})
    if not wanted:
        return []
    if pg.enabled():
        return await _successors_from_heads(org, wanted, scope)
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "rows": wanted}
    in_label, in_names = await label_scope.terms(
        params, org=org, targets={target_of(r.namespace) for r in wanted}, table="loom.memory"
    )
    in_scope = scope_and(scope, params)
    pooled = (
        "org = {org:String} AND (namespace, agent, user_id, session_id, memory_key) "
        "IN {rows:Array(Tuple(String, String, String, String, String))}"
    )
    # A key's versions from before it was replaced name nothing: '' would add the zero id.
    in_keys = final_reads.keys_holding(
        "loom.memory",
        "namespace, agent, user_id, session_id, memory_key",
        f"org = {{org:String}} AND {in_names} AND memory_id IN (SELECT "
        f"toUUIDOrZero(superseded_by) FROM loom.memory WHERE {pooled} AND superseded_by != '')",
    )
    found = await query_all_sliced(
        ch,
        f"""
        SELECT m.namespace AS namespace, m.agent AS agent, m.user_id AS user_id,
               m.session_id AS session_id, m.memory_key AS memory_key,
               m.superseded_by AS superseded_by,
               if(isNull(s.deleted_at), s.memory_key, '') AS successor_key,
               s.mid != '' AS successor_read,
               toString(coalesce(m.invalid_at, m.updated_at, m.created_at)) AS superseded_at
        FROM (
            SELECT namespace, agent, user_id, session_id, memory_key, superseded_by,
                   invalid_at, updated_at, created_at
            FROM loom.memory FINAL
            WHERE {pooled}
              AND {in_label}
              AND status = 'superseded'
              AND tombstoned_at IS NULL{in_scope}
        ) AS m
        LEFT JOIN (
            SELECT namespace, toString(memory_id) AS mid, memory_key, tombstoned_at AS deleted_at
            FROM loom.memory FINAL
            PREWHERE org = {{org:String}} AND {in_keys}
            WHERE {in_label}{in_scope}
            ORDER BY isNotNull(deleted_at), version DESC
            LIMIT 1 BY namespace, mid
        ) AS s ON s.namespace = m.namespace AND s.mid = m.superseded_by
        SETTINGS select_sequential_consistency = 0, enable_shared_storage_snapshot_in_query = 1,
            use_query_condition_cache = 0
        """,
        params,
        "rows",
    )
    return [SupersededSuccessor.from_row(r) for r in found]


async def _successors_from_heads(
    org: str, rows: list[RowKey], scope: ReadFilters
) -> list[SupersededSuccessor]:
    """`superseded_successors` from the heads: the pooled rows' heads by key, then the
    successors' newest heads by id, deleted ones too, both inside `scope` and scoped by
    their namespaces' targets. `superseded_at` becomes the string ClickHouse's toString
    writes, as the ClickHouse read returns it."""
    old = await pg_memory.superseded_heads(org, rows, scope=scope)
    successors = await pg_memory.successor_heads(
        org,
        sorted({h["namespace"] for h in old}),
        _uuid_strings([h["superseded_by"] for h in old]),
        scope=scope,
    )
    out = []
    for h in old:
        key, live = successors.get((h["namespace"], h["superseded_by"]), ("", False))
        out.append(
            SupersededSuccessor.from_row(
                {
                    **h,
                    "superseded_at": str(h["superseded_at"]),
                    "successor_key": key if live else "",
                    "successor_read": (h["namespace"], h["superseded_by"]) in successors,
                }
            )
        )
    return out


async def successor_ids(
    org: str,
    namespaces: list[str],
    memory_ids: list[str],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], str]:
    """The id that replaced each `superseded` row of `memory_ids`, by (target namespace, id):
    the next link of a chain, from the memory authority. A row outside `scope` or the
    request's label scope, or of another status, is absent. Malformed ids are skipped."""
    ids = _uuid_strings(memory_ids)
    nss = sorted({target_of(str(n)) for n in namespaces if n})
    if not ids or not nss:
        return {}
    if pg.enabled():
        links = await pg_memory.successor_ids(org, nss, ids, scope=scope)
        return {(target_of(ns), mid): by for (ns, mid), by in links.items() if by}
    return {
        (ns, r["memory_id"]): r["superseded_by"]
        for ns in nss
        for r in await statuses_by_ids(org, ns, ids, scope=scope, ch=ch)
        if r["status"] == "superseded" and r["superseded_by"]
    }


async def find_duplicate_pairs(
    org: str,
    namespace: str,
    *,
    key_prefix: str = "",
    limit: int = 500,
    ch: _CHClient | None = None,
) -> list[DuplicatePair]:
    """Live `status='duplicate'` rows of a namespace that name a canonical
    (`duplicate_of != ''`), with the name each is stored under, the identity it was
    written under and its label columns — the worklist of `memory.dedup_collapse`. The rows
    of the derived shadow the request reads are among them. Each stored row is a pair of
    its own, so a kept version there and the row of the target whose memory_id it shares
    are two, as are two keys of one name that hold one id. Ordered by key, name and
    identity, which `FINAL` makes unique, so a bounded pass is deterministic; `key_prefix`
    narrows it. The status is no part of the sort key, so the read scans the namespace by
    its names and holds the request's store figures back by its scope
    (`request_work.withhold_store_parts_under`)."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "lim": int(limit)}
    label = label_scope.without_requested(await label_scope.scope(org, [namespace]))
    await request_work.withhold_store_parts_under(org, label)
    where = [
        "org = {org:String}",
        label_scope.namespaces_sql(label, params, table="loom.memory"),
        "tombstoned_at IS NULL",
        "status = 'duplicate'",
        "duplicate_of != ''",
    ]
    if key_prefix:
        where.append("startsWith(memory_key, {prefix:String})")
        params["prefix"] = key_prefix
    rows = await ch.query_all(
        f"""
        SELECT toString(memory_id) AS memory_id, namespace, memory_key, agent, user_id,
               session_id, duplicate_of, label_set_id, reach_removed
        FROM loom.memory FINAL
        WHERE {" AND ".join(where)}
        ORDER BY memory_key, namespace, agent, user_id, session_id
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )
    return [DuplicatePair.from_row(r) for r in rows]


async def clear_duplicate_tag(
    org: str,
    memory_id: str,
    *,
    namespace: str,
    duplicate_of: str,
    ch: _CHClient | None = None,
    skip: Callable[[MemoryRow], bool] | None = None,
) -> bool:
    """Flip `namespace`'s `status='duplicate'` row back to 'active' and clear
    `duplicate_of`. Used by `memory.dedup_resolve` decisions
    `keep_duplicate` (the dup wins; it becomes the canonical) and
    `keep_both` (both stay live as peers). `namespace` is the name the row is stored
    under, a labelled row's derived shadow, whose head is read current with no label
    condition (`heads_by_ids_for_write`); `skip(head)` leaves a head the caller may not
    act on, as one gone.

    A new version carrying every column (so `memory_versions`, history and
    rollback record the flip), and the embeddings mirror re-emitted with the
    new status, which is what memory.search reads. False when no live row
    has that id, `skip` leaves it, or it is no longer a duplicate of `duplicate_of`
    (resolved or flagged anew since)."""
    ch = ch or _default_client()
    heads = await heads_by_ids_for_write(org, namespace, [memory_id], ch=ch, strong=True)
    existing = heads.get(memory_id)
    if (
        existing is None
        or (skip is not None and skip(existing))
        or existing.status != "duplicate"
        or existing.duplicate_of != duplicate_of
    ):
        return False
    row = build_memory_version_row(
        existing, status="active", duplicate_of="", version=version_over(existing)
    )
    await insert_versions_over_heads([row], [existing], ch=ch)
    await mirror_status_to_embeddings([row], ch=ch)
    return True
