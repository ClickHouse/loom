"""Worker scans over the memory tables: expired rows for the expiry sweep,
the embedding queue — stubs to embed and memories with no embedding row —
and the live entity_vectors rows a dead key's re-emit tombstones.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import Any, NamedTuple

from server.core import label_scope, org_registry, pg
from server.core.label_scope import LabelScope, admits
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.memory.domain.excerpt import ESCAPED_TEXT_RE2
from server.memory.domain.memory_types import NON_SEARCHABLE_TYPES
from server.memory.domain.repair_walk import Key, KeySlice, key_of
from server.memory.store.key_slices import slice_where
from server.memory.store.rows import (
    EMBEDDING_KEY_COLUMNS,
    IDENTITY_COLUMNS,
    MemoryRow,
    _hydrate,
    identity_key,
    key_in_namespace,
    next_version,
)
from server.memory.store.sql import (
    _INDEX_SET_MAX_KEYS,
    _MEMORY_FINAL_PROJECTION,
    _SEQUENTIAL,
    attested_sql,
)

_NOT_TTL_MANAGED = (
    " AND (org, namespace) NOT IN"
    " (SELECT org, namespace FROM loom.namespaces FINAL WHERE retention_days > 0)"
)

# A lock in force that refuses the row's post-action (memory_lock.REFUSES:
# read_only refuses every action, no_delete the tombstone — the action for
# an empty or unknown `on_expire`) keeps the row out of the batch. Filtered
# BEFORE the LIMIT: the sweep skips such a row, so a batch of them would be
# read again every pass and starve every other tenant's expiries.
_NOT_LOCKED_AGAINST_EXPIRY = (
    " AND NOT (lock_mode != '' AND (lock_until IS NULL OR lock_until > now())"
    " AND (lock_mode = 'read_only'"
    " OR (lock_mode = 'no_delete' AND expires_at IS NOT NULL"
    " AND on_expire NOT IN ('demote', 'anonymize'))))"
)

# loom.memory's sort key: what FINAL collapses on, and what a keyed read names
# so the primary index prunes it.
_MEMORY_KEY = ", ".join(IDENTITY_COLUMNS)

# The FINAL read pairs the statement's column list with each key's values, so both come
# from loom.memory_embeddings' sort key.
_STUB_KEY = ", ".join(EMBEDDING_KEY_COLUMNS)
# The type a list of those keys binds as: `_stub_key` sends each column's value as a String.
_STUB_KEYS_TYPE = f"Array(Tuple({', '.join(['String'] * len(EMBEDDING_KEY_COLUMNS))}))"


async def find_expired_candidates(
    *,
    batch_size: int = 500,
    org_filter: str | None = None,
    namespace_filter: str | None = None,
    label: LabelScope | None = None,
    refused: Sequence[str],
    ch: _CHClient | None = None,
) -> list[MemoryRow]:
    """Due expiries and observation demotions, oldest deadline first.

    The sweep checks locks before the limit, then reads the full version it
    will update. Refused orgs wait without taking a slot. `label`, the request's scope of
    `namespace_filter` (`memory.sweep_expired`), leaves out the rows of the namespace it
    leaves out by their removal entries (`label_scope.removals_and`), before the limit:
    such a row is no candidate of its caller's pass, and takes no slot of one. The worker
    passes none, and reads every row.
    """
    ch = ch or _default_client()
    # Under the ClickHouse authority a namespace with `retention_days` is deleted by its
    # own table TTL (`storage.retention_overrides`, keyed on
    # coalesce(expires_at, created_at + N)); a version row the sweep writes
    # there is already past that TTL and the next merge drops it, so the live
    # row stays and every pass rewrites it. Those rows are the TTL's. Under the
    # Postgres authority loom.memory has no retention TTL: every row is the sweep's.
    # An observation's confidence change has its own deadline. It never
    # changes the table TTL, even if retention changed after the capture.
    expiry_scope = "" if pg.enabled() else _NOT_TTL_MANAGED
    extra = _NOT_LOCKED_AGAINST_EXPIRY
    params: dict[str, Any] = {"lim": int(batch_size)}
    if org_filter:
        extra += " AND org = {org_filter:String}"
        params["org_filter"] = org_filter
    if namespace_filter:
        extra += " AND namespace = {ns_filter:String}"
        params["ns_filter"] = namespace_filter
        if label is not None:
            extra += label_scope.removals_and(label, namespace_filter, params)
    extra += org_registry.ch_refused_sql("org", refused, params)
    # DateTime wraps at 2106. A future timer must never take a due row's
    # slot. Count fixed days in seconds, as the head recheck does.
    demote_at = "(toUInt64(toUnixTimestamp(created_at)) + toUInt64(capture_demote_days) * 86400)"
    due_at = f"coalesce(toUInt64(toUnixTimestamp(expires_at)), {demote_at})"
    due = f"""tombstoned_at IS NULL AND (
          (expires_at IS NOT NULL AND expires_at <= now(){expiry_scope})
          OR (expires_at IS NULL AND capture_demote_days IS NOT NULL
              AND {demote_at} <= toUnixTimestamp(now()) AND pinned = 0 AND verified_by = '')
          ){extra}"""
    # Ask whether anything has expired before any read under FINAL. The probe
    # is narrow and not FINAL: a live version that qualifies is a physical
    # row, so an empty probe means an empty sweep; a superseded version that
    # still qualifies only costs the reads that follow.
    probe = await ch.query_all(
        f"""
        SELECT 1
        FROM loom.memory
        WHERE {due}
        LIMIT 1
        """,
        params={k: v for k, v in params.items() if k != "lim"},
    )
    if not probe:
        return []
    # The batch is read by key. Under FINAL the WHERE applies after the merge,
    # and ClickHouse reads the projection's other columns for the kept rows
    # alone only by lazy materialization, which it skips while the table
    # carries a patch part (a retention restamp writes one on loom.memory): a
    # statement that filters the projection then reads every stored value of
    # the table for one batch. This one names the batch's keys first, each
    # level restricted by the full sort key of the one inside it, so the
    # primary index prunes a FINAL read to the granules of its keys:
    #   holders  no FINAL, the probe's columns over the table: the keys that
    #            hold a qualifying physical row. Every due head is one (see
    #            the probe), and so is a version a pass superseded that waits
    #            for its merge.
    #   heads    FINAL, narrow columns: of the holders' heads the ones still
    #            due, oldest expiry first, at most the batch. A superseded
    #            version is dropped here, before the LIMIT, so however many
    #            wait for a merge they take no slot from a due row. Past
    #            _INDEX_SET_MAX_KEYS holders (the batch, when that is larger)
    #            this read is not pruned: it takes the narrow columns of the
    #            table.
    #   rows     FINAL over the batch's keys: the projection.
    rows = await ch.query_all(
        _MEMORY_FINAL_PROJECTION
        + f"""
        WHERE ({_MEMORY_KEY}) IN (
            SELECT {_MEMORY_KEY}
            FROM loom.memory FINAL
            WHERE ({_MEMORY_KEY}) IN (
                SELECT {_MEMORY_KEY}
                FROM loom.memory
                WHERE {due}
            )
              AND {due}
            ORDER BY {due_at} ASC
            LIMIT {{lim:UInt32}}
        )
          AND {due}
        ORDER BY {due_at} ASC
        LIMIT {{lim:UInt32}}
        {_SEQUENTIAL}
        """,
        params=params,
        # The batch's own keys always prune the read of its rows.
        settings={
            "use_index_for_in_with_subqueries_max_values": max(int(batch_size), _INDEX_SET_MAX_KEYS)
        },
    )
    return [_hydrate(r) for r in rows]


async def find_embedding_stubs(
    *,
    batch_size: int,
    max_attempts: int,
    org_filter: str | None = None,
    namespace_filter: str | None = None,
    exclude_orgs: Collection[str],
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """memory_embeddings rows with embedding_dim=0 (stubs) that haven't
    been poisoned. Used by the embedding_worker. `exclude_orgs` (orgs whose
    model calls are switched off, and those `org_registry.work_refused` lists)
    leaves their stubs where they are. Held stubs
    wait until `embed_retry_at` before taking a slot.

    `version` rides along so the worker can write its replacement at
    stub_version + 1: newer than the stub it read, older than any row a
    later memory.set wrote in the meantime (fence, see _carry_signals)."""
    from server.core.ch_params import chunks

    ch = ch or _default_client()
    extra_where = ""
    params: dict[str, Any] = {"lim": int(batch_size), "ma": int(max_attempts)}
    if org_filter is not None:
        extra_where += " AND org = {org_filter:String}"
        params["org_filter"] = org_filter
    if namespace_filter is not None:
        extra_where += " AND namespace = {ns_filter:String}"
        params["ns_filter"] = namespace_filter
    extra_where += org_registry.ch_refused_sql("org", sorted(exclude_orgs), params, "exclude_orgs")
    # Two statements. The first names the window's keys, the newest batch x 4, without
    # FINAL: under FINAL the WHERE applies after the merge, so it would read every
    # selected column of every row (3.1 GB and 488k rows per pass) to find an empty
    # queue.
    # - A holder is a key with a due stub row, found through the embedding_dim index
    #   (migration 173). A key the worker has filled keeps its stub version until a
    #   merge, so each holder is judged by its newest row before the LIMIT: one write
    #   queues thousands (an import, a restore), and the versions the worker filled are
    #   newer than those it has not. A stub row in another month's partition than its
    #   key's newest row never merges with it, so that key stays a holder on every pass.
    # - A held row makes no key a holder: a hold rewrites the stub at version + 1, not yet
    #   due, and only the earlier due row counts until a merge drops it (_carry_signals).
    # - The floor: version >= the oldest due stub row's version. A row below it is never
    #   a holder's newest, so no verdict changes, and the `version` minmax index skips
    #   the granules whose rows all fall below it. Past _INDEX_SET_MAX_KEYS holder keys
    #   the primary index prunes by the holders' namespaces alone, and one floor serves
    #   them all: a due stub as old as their rows makes the read take those namespaces
    #   whole, never the vectors. The cap bounds every IN set, so past as many holder
    #   namespaces only the floor prunes.
    # The second is the FINAL read of those keys, pruned by the primary index.
    holding = f"""
            FROM loom.memory_embeddings
            PREWHERE embedding_dim = 0
            WHERE tombstoned_at IS NULL
              AND embed_failed_at IS NULL
              AND embed_attempts < {{ma:UInt16}}
              AND (embed_retry_at IS NULL OR embed_retry_at <= now64(3))
              {extra_where}"""
    stub_keys = await ch.query_all(
        f"""
        SELECT {_STUB_KEY}
        FROM loom.memory_embeddings
        WHERE (org, namespace) IN (SELECT DISTINCT org, namespace {holding})
          AND version >= (SELECT min(version) {holding})
          AND ({_STUB_KEY}) IN (SELECT {_STUB_KEY} {holding})
          {extra_where}
        GROUP BY {_STUB_KEY}
        HAVING argMax(embedding_dim, version) = 0
           -- argMax skips NULLs: test IS NULL inside it, or an older tombstoned
           -- row (a high write's fence) hides the newer live stub above it
           AND argMax(tombstoned_at IS NULL, version) = 1
           AND argMax(embed_failed_at IS NULL, version) = 1
           AND argMax(embed_attempts, version) < {{ma:UInt16}}
           AND argMax(embed_retry_at IS NULL OR embed_retry_at <= now64(3), version) = 1
        ORDER BY max(version) DESC
        LIMIT {{cand_lim:UInt32}}
        """,
        params={**params, "cand_lim": int(batch_size) * 4},
        settings={"use_index_for_in_with_subqueries_max_values": _INDEX_SET_MAX_KEYS},
    )
    if not stub_keys:
        return []
    # The keys go to the FINAL read in parameters that each fit one form field
    # (server/core/ch_params.py): a few hundred cell-shaped keys exceed it.
    parts = list(chunks([_stub_key(r) for r in stub_keys]))
    rows: list[dict[str, Any]] = []
    for part in parts:
        rows.extend(await _stub_rows(ch, part, params, extra_where))
    if len(parts) > 1:
        _oldest_first(rows)
    return rows[: int(batch_size)]


def _oldest_first(rows: list[dict[str, Any]]) -> None:
    """Sort the rows of several sliced reads by `created_at`, oldest first, as each
    slice's statement ordered its own."""
    rows.sort(key=lambda r: (r.get("created_at") is None, r.get("created_at") or 0))


def _stub_key(r: dict[str, Any]) -> tuple[str, ...]:
    return tuple(str(r[c]) for c in EMBEDDING_KEY_COLUMNS)


async def _stub_rows(
    ch: _CHClient,
    keys: list[tuple[str, ...]],
    params: dict[str, Any],
    extra_where: str,
) -> list[dict[str, Any]]:
    """Read the chosen keys' stubs oldest first, rechecking under FINAL that each key's
    newest row is still a due stub."""
    rows: list[dict[str, Any]] = await ch.query_all(
        f"""
        SELECT org, namespace, agent, user_id, session_id, memory_key,
               memory_type, scope, content_excerpt, embedding_model, created_at,
               embed_attempts, run_id, entities, tags, files, concepts,
               valid_at, valid_to, invalid_at, expires_at,
               temporal_anchor, temporal_confidence,
               reinforcement_count, last_reinforced_at,
               mentioned_at, source_resource_id, status, confidence,
               memory_key_embedding, memory_key_embedding_dim,
               source_class, verified, conflict_checked_at, content_sha256,
               readers, label_set_id, reach_removed, version
        FROM loom.memory_embeddings FINAL
        WHERE ({_STUB_KEY}) IN {{keys:{_STUB_KEYS_TYPE}}}
          AND embedding_dim = 0
          AND tombstoned_at IS NULL
          AND embed_failed_at IS NULL
          AND embed_attempts < {{ma:UInt16}}
          AND (embed_retry_at IS NULL OR embed_retry_at <= now64(3))
          {extra_where}
        ORDER BY created_at ASC
        LIMIT {{lim:UInt32}}
        """,
        params={**params, "keys": keys},
    )
    return rows


# The loom.memory columns an embedding row mirrors, named as loom.memory_embeddings names
# them, for `build_embedding_row(**row)`: only columns that exist on loom.memory
# (`build_embedding_row` supplies `scope`'s default). `status`, `invalid_at` and `verified`
# are carried: a default here would revive a superseded fact, or drop a current attestation,
# for every reader of the embedding row. `verified` is the attestation's current state
# (trust.verification_state human/process), as memory.verify mirrors it. `content_excerpt`
# is the whole stored value; a caller trims it. Each column's expression over the memory row
# `m` (a reconcile's bulk stubs read it too).
EMBEDDING_MIRROR: dict[str, str] = {
    **{c: f"m.{c}" for c in (*IDENTITY_COLUMNS, "memory_type")},
    "content_excerpt": "m.value",
    **{
        c: f"m.{c}"
        for c in (
            "run_id",
            "entities",
            "tags",
            "readers",
            "files",
            "concepts",
            "valid_at",
            "valid_to",
            "expires_at",
            "temporal_anchor",
            "temporal_confidence",
            "reinforcement_count",
            "last_reinforced_at",
            "mentioned_at",
            "source_resource_id",
            "status",
            "confidence",
            "source_class",
            "invalid_at",
            # The row's label set and removals (`label_scope.DEPENDENT_COLUMNS`).
            "label_set_id",
            "reach_removed",
            # The principals the memory row names as its readers.
            "readers",
        )
    },
    "verified": f"toUInt8({attested_sql('m.')})",
    "content_sha256": "m.content_sha256",
    "created_at": "m.created_at",
}
_EMBEDDING_MIRROR_COLUMNS = ", ".join(
    expr if expr == f"m.{c}" else f"{expr} AS {c}" for c, expr in EMBEDDING_MIRROR.items()
)


class ReindexPosition(NamedTuple):
    """Where a memory.reindex page ended, in its order: created_at (epoch seconds), then
    the identity tuple. A position of the walk's second part has `at` `DOCUMENT_WALK`."""

    at: int
    agent: str
    user: str
    session: str
    key: str

    @classmethod
    def of(cls, row: dict[str, Any]) -> ReindexPosition:
        """The position of a row `find_memories_to_reindex` returned."""
        return cls(
            int(row["created_at_s"]),
            str(row["agent"]),
            str(row["user_id"]),
            str(row["session_id"]),
            str(row["memory_key"]),
        )


# The `at` of a position in memory.reindex's second part, over the search documents that
# hold an escape: below every memory's creation, so a build that walks memories alone reads
# none below it and ends the walk.
DOCUMENT_WALK = -1
# not a setting: the vectors, in key order, one call of memory.reindex's second part reads
# the excerpts of; the caller's `limit` bounds what a call re-embeds. Each excerpt read is
# a `FINAL` read of the window's granules after its position, tens of MB at this size
# whatever the namespace holds, and a call reads on within the window only past excerpts
# whose heads it leaves out (`_escaped_page`, docs/operations/maintenance.md).
_DOCUMENT_WINDOW = 50_000

# A vector's identity after a position's (`{agent}`, `{user}`, `{session}`, `{key}`) and
# at or before an end's (`{end_agent}`, ...), in the walk's key order. Spelled out column
# by column so that the primary index (org, namespace, agent, user_id, session_id, scope,
# embedding_model, memory_key) skips the granules outside: it does not read a tuple
# comparison of these four columns.
_AFTER = """(agent > {agent:String} OR (agent = {agent:String} AND (user_id > {user:String}
              OR (user_id = {user:String} AND (session_id > {session:String}
              OR (session_id = {session:String} AND memory_key > {key:String}))))))"""
_UP_TO = """(agent < {end_agent:String} OR (agent = {end_agent:String}
              AND (user_id < {end_user:String} OR (user_id = {end_user:String}
              AND (session_id < {end_session:String} OR (session_id = {end_session:String}
              AND memory_key <= {end_key:String}))))))"""


async def find_memories_to_reindex(
    org: str,
    namespace: str,
    *,
    embedding_model: str,
    force: bool,
    limit: int,
    label: LabelScope,
    after: ReindexPosition | None = None,
    ch: _CHClient | None = None,
) -> tuple[list[dict[str, Any]], ReindexPosition | None]:
    """memory.reindex's input below `after`, a walk in two parts, and the position of the
    page's last row when the page is full (None once the walk ended). Each row carries
    the epoch seconds of its position (`created_at_s`, `ReindexPosition.of`). Both parts
    read the namespace's own rows that `label`, the caller's scope of it, keeps: a row it
    leaves out by its removal entries (`label_scope.removals_and`) is read as no row, so
    the set of rows walked holds none the caller is not served, and a page of the second
    part is cut after `_document_rows` judged its heads (`_escaped_page`). The end of the
    second part's window, where a short page ends, can still follow a vector row of a
    hidden key that does not carry the key's removal (`_window_end`).

    1. The namespace's live memories, newest first, as embedding-mirror rows
       (`_EMBEDDING_MIRROR_COLUMNS`). Without `force`, only memories (by the whole identity:
       one key is often written per user) with no vector under `embedding_model`: no live
       embedding row of the model (the model is part of the embeddings sort key, so an
       old-model row coexists with the new one), or only a stub, waiting or marked failed.
    2. Then, at `DOCUMENT_WALK`, in key order, the namespace's live vectors of the model
       whose excerpt holds a non-ASCII character as its JSON escape (`ESCAPED_TEXT_RE2`),
       which `build_excerpt` reads back: a memory's (only without `force`, which read them
       all in part 1) as its mirror row, and a shared copy's as its own row
       (`shared.reindex_copies`), each with that excerpt (`stored_excerpt`). A call reads
       the excerpts of the next `_DOCUMENT_WINDOW` vectors at most, so a page can be short,
       or empty, before the walk ends.

    The rows memory.set never embeds are never returned: a 'high'-sensitivity row stays out
    of every search leg by having no embedding row, and episodic/profile rows are
    unsearchable. Part 1 reads the page whole in one statement: under `ORDER BY ... LIMIT`
    ClickHouse reads `m.value` only for the rows the limit keeps (lazy materialization, on
    by default for limits up to 10,000), `FINAL` too. Part 2 reads the window's last key,
    then the excerpts of the window and the rows of the keys they name, reading on within
    the window past the keys whose rows it leaves out."""
    ch = ch or _default_client()
    rows: list[dict[str, Any]] = []
    position: ReindexPosition | None = None
    if after is None or after.at != DOCUMENT_WALK:
        rows = await _memories_to_reindex(
            org,
            namespace,
            embedding_model,
            force=force,
            limit=limit,
            label=label,
            after=after,
            ch=ch,
        )
        if len(rows) >= limit:
            position = ReindexPosition.of(rows[-1])
        after = None
    if position is None:
        found, position = await _escaped_page(
            org,
            namespace,
            embedding_model,
            force=force,
            need=limit - len(rows),
            label=label,
            after=after,
            ch=ch,
        )
        rows += found
    return await _with_versions(org, namespace, embedding_model, rows, ch=ch), position


async def _memories_to_reindex(
    org: str,
    namespace: str,
    embedding_model: str,
    *,
    force: bool,
    limit: int,
    label: LabelScope,
    after: ReindexPosition | None,
    ch: _CHClient,
) -> list[dict[str, Any]]:
    """Part 1 of `find_memories_to_reindex`: a page of memories below `after`, of those
    `label` keeps, judged on the head (`FINAL`)."""
    params: dict[str, Any] = {}
    removals = label_scope.removals_and(label, namespace, params)
    missing_only = (
        ""
        if force
        else """
          AND (m.agent, m.user_id, m.session_id, m.memory_key) NOT IN (
              SELECT agent, user_id, session_id, memory_key FROM loom.memory_embeddings FINAL
              WHERE org = {org:String} AND namespace = {ns:String}
                AND embedding_model = {model:String}
                AND tombstoned_at IS NULL
                AND embedding_dim > 0
          )"""
    )
    below = (
        ""
        if after is None
        else """
          AND (toUnixTimestamp(m.created_at), m.agent, m.user_id, m.session_id, m.memory_key)
              < ({at:Int64}, {agent:String}, {user:String}, {session:String}, {key:String})"""
    )
    return await ch.query_all(
        f"""
        SELECT {_EMBEDDING_MIRROR_COLUMNS}, m.version AS version,
               toUnixTimestamp(m.created_at) AS created_at_s
        FROM loom.memory AS m FINAL
        WHERE m.org = {{org:String}} AND m.namespace = {{ns:String}}
          AND m.tombstoned_at IS NULL
          AND m.sensitivity != 'high'
          AND m.memory_type NOT IN {{unsearchable:Array(String)}}{removals}{missing_only}{below}
        ORDER BY m.created_at DESC, m.agent DESC, m.user_id DESC, m.session_id DESC,
                 m.memory_key DESC
        LIMIT {{lim:UInt32}}
        """,
        params={
            **params,
            "org": org,
            "ns": namespace,
            "model": embedding_model,
            "lim": int(limit),
            "unsearchable": sorted(NON_SEARCHABLE_TYPES),
            **(after._asdict() if after else {}),
        },
    )


async def _escaped_page(
    org: str,
    namespace: str,
    embedding_model: str,
    *,
    force: bool,
    need: int,
    label: LabelScope,
    after: ReindexPosition | None,
    ch: _CHClient,
) -> tuple[list[dict[str, Any]], ReindexPosition | None]:
    """Part 2 of `find_memories_to_reindex`: the first `need` rows after `after`, within
    the next `_DOCUMENT_WINDOW` vectors (`_window_end`), that `_document_rows` keeps, and
    the position of the last when there are `need`, else the window's end. The excerpts are
    read `need` at first, then on past the last one read within the same window, each read
    on sized by `_read_on`: a key whose head `_document_rows` leaves out, such as one whose
    vector does not carry the removal its head carries, fills no page and ends none. A read
    on reads only the window's granules after its position."""
    end = await _window_end(
        org, namespace, embedding_model, force=force, label=label, after=after, ch=ch
    )
    kept: list[dict[str, Any]] = []
    read, size = 0, need
    while True:
        documents = await _escaped_excerpts(
            org,
            namespace,
            embedding_model,
            force=force,
            limit=size,
            label=label,
            after=after,
            end=end,
            ch=ch,
        )
        read += len(documents)
        kept += await _document_rows(org, namespace, embedding_model, documents, label, ch=ch)
        if len(kept) >= need:
            return kept[:need], ReindexPosition.of(kept[need - 1])
        if len(documents) < size:
            return kept, end
        after = ReindexPosition.of(documents[-1])
        size = _read_on(need - len(kept), read, len(kept), size)


def _read_on(short: int, read: int, kept: int, size: int) -> int:
    """The excerpts the next read of part 2's page takes when `short` rows are missing
    after `read` excerpts of which `_document_rows` kept `kept`, the last read taking
    `size`: as many as fill `short` at the share kept so far, at least `short`, and at most
    four times `size` and the window; four times `size` while none was kept."""
    wanted = -(-short * read // kept) if kept else 4 * size
    return min(max(short, wanted), 4 * size, _DOCUMENT_WINDOW)


def _walk_params(
    org: str,
    namespace: str,
    embedding_model: str,
    force: bool,
    label: LabelScope,
    after: ReindexPosition | None,
) -> tuple[dict[str, Any], str, str]:
    """The parameters both reads of part 2 bind, the condition of a vector after `after`
    ('' for none) and the removal term of `label`."""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "model": embedding_model,
        "scopes": ["shared"] if force else ["private", "shared"],
        **(after._asdict() if after else {}),
    }
    removals = label_scope.removals_and(label, namespace, params)
    above = f"\n          AND {_AFTER}" if after else ""
    return params, above, removals


async def _window_end(
    org: str,
    namespace: str,
    embedding_model: str,
    *,
    force: bool,
    label: LabelScope,
    after: ReindexPosition | None,
    ch: _CHClient,
) -> ReindexPosition | None:
    """The key of the `_DOCUMENT_WINDOW`th vector of the model after `after`, positioned at
    `DOCUMENT_WALK`: the last of part 2's window, None when the window reaches the
    namespace's end. It is read from the key columns alone, without FINAL and in the
    table's own order, so ClickHouse stops at it (a key's older rows only shorten the
    window), under the removal term of `label`, so the window counts only the vector rows
    it keeps. A hidden key's vector row that does not carry its removal still counts, so it
    can be the window's end, where a short page's position is: an older version until its
    merge, or a head vector without it."""
    params, above, removals = _walk_params(org, namespace, embedding_model, force, label, after)
    ends = await ch.query_all(
        f"""
        SELECT agent, user_id, session_id, memory_key FROM loom.memory_embeddings
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND scope IN {{scopes:Array(String)}}
          AND embedding_model = {{model:String}}{above}{removals}
        ORDER BY agent, user_id, session_id, scope, embedding_model, memory_key
        LIMIT 1 OFFSET {{last:UInt32}}
        """,
        params={**params, "last": _DOCUMENT_WINDOW - 1},
    )
    return ReindexPosition.of({**ends[0], "created_at_s": DOCUMENT_WALK}) if ends else None


async def _escaped_excerpts(
    org: str,
    namespace: str,
    embedding_model: str,
    *,
    force: bool,
    limit: int,
    label: LabelScope,
    after: ReindexPosition | None,
    end: ReindexPosition | None,
    ch: _CHClient,
) -> list[dict[str, Any]]:
    """The identity, scope and excerpt of the first `limit` live vectors of the model after
    `after` and at or before `end` (the namespace's end for None) whose excerpt holds an
    escape, in key order, positioned at `DOCUMENT_WALK`. They are read under FINAL with
    every condition on the sorting key a PREWHERE, the window's bounds included, so only
    the window's granules are read, and judged on the head by the removal term of
    `label`."""
    params, above, removals = _walk_params(org, namespace, embedding_model, force, label, after)
    up_to = ""
    if end is not None:
        up_to = f"\n          AND {_UP_TO}"
        params |= {f"end_{k}": v for k, v in end._asdict().items() if k != "at"}
    return await ch.query_all(
        f"""
        SELECT agent, user_id, session_id, memory_key, scope,
               content_excerpt AS stored_excerpt, {{walk:Int64}} AS created_at_s
        FROM loom.memory_embeddings FINAL
        PREWHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND scope IN {{scopes:Array(String)}} AND embedding_model = {{model:String}}{above}{up_to}
        WHERE tombstoned_at IS NULL AND embedding_dim > 0
          AND match(content_excerpt, {{escaped:String}}){removals}
        ORDER BY agent, user_id, session_id, memory_key
        LIMIT {{lim:UInt32}}
        """,
        params={
            **params,
            "escaped": ESCAPED_TEXT_RE2,
            "walk": DOCUMENT_WALK,
            "lim": int(limit),
        },
    )


async def _document_rows(
    org: str,
    namespace: str,
    embedding_model: str,
    documents: list[dict[str, Any]],
    label: LabelScope,
    *,
    ch: _CHClient,
) -> list[dict[str, Any]]:
    """The rows of part 2's `documents`, in their order: a memory's live, embedded head as
    its mirror row, a live shared copy's vector row (`shared.reindex_copies`); a key with
    neither is left out, and so is a memory head `label` leaves out, one written since
    its vector was read or whose vector does not carry its removal."""
    from server.memory.store.shared import reindex_copies

    private = [(org, namespace, *key_in_namespace(d)) for d in documents if d["scope"] != "shared"]
    shared = [d["memory_key"] for d in documents if d["scope"] == "shared"]
    heads = [r for r in await memory_mirror_rows_for_keys(private, ch=ch) if admits(r, label)]
    found = {
        key_in_namespace(r): r
        for r in heads + await reindex_copies(org, namespace, embedding_model, shared, ch=ch)
    }
    return [
        {**row, "stored_excerpt": d["stored_excerpt"], "created_at_s": d["created_at_s"]}
        for d in documents
        if (row := found.get(key_in_namespace(d)))
    ]


async def _with_versions(
    org: str, namespace: str, embedding_model: str, rows: list[dict[str, Any]], *, ch: _CHClient
) -> list[dict[str, Any]]:
    """`rows` with the version each reindexed row is written at. A memory's row is written
    one above the newest of its memory row and its key's rows of this model (an
    embedding-only re-emit or a stub tombstone can sit above the memory row), not at a
    version drawn after the embed call: a 'high' write that lands meanwhile fences above
    it. Keyed reads, a form field of keys each. They can also see a high write's fence
    landing after the row read; the reindex re-reads the heads after its insert for that
    (`memory.reindex`), against the version it read (`memory_version`). A shared copy's
    row is written one above the vector it replaces, as the embedding worker fills one."""
    newest = await query_all_sliced(
        ch,
        """
        SELECT agent, user_id, session_id, memory_key, max(version) AS ev
        FROM loom.memory_embeddings
        WHERE org = {org:String} AND namespace = {ns:String}
          AND embedding_model = {model:String}
          AND (agent, user_id, session_id, memory_key)
              IN {keys:Array(Tuple(String, String, String, String))}
        GROUP BY agent, user_id, session_id, memory_key
        """,
        {
            "org": org,
            "ns": namespace,
            "model": embedding_model,
            "keys": [key_in_namespace(r) for r in rows if r.get("scope") != "shared"],
        },
        "keys",
    )
    ev = {key_in_namespace(n): int(n["ev"]) for n in newest}
    return [
        {**r, "version": int(r["version"]) + 1}
        if r.get("scope") == "shared"
        else {
            **r,
            "memory_version": int(r["version"]),  # the head it read; the caller re-checks it
            "version": max(int(r["version"]), ev.get(key_in_namespace(r), 0)) + 1,
        }
        for r in rows
    ]


def in_flight_cutoff(version: int) -> int:
    """The version below which a repair scan drawn at `version` judges a row:
    `orphan_vector_reconcile_grace_seconds` below it, in the version's nanoseconds. The
    orphan scan judges a row at the bound too; the drift scan does not. A write stores
    its memory rows and then their embedding rows, so a younger row may have its other
    insert in flight: it is neither an orphan nor drift yet."""
    from server.settings import settings

    grace = max(0, int(settings.orphan_vector_reconcile_grace_seconds))
    return max(0, int(version) - grace * 1_000_000_000)


# The left side of both orphan scans past the join: a live head that is embedded, older
# than the grace. A 'high' row has no embedding row BY DESIGN; without its filter the
# reconcile would re-embed one right after the sensitivity sweep tombstoned its vector, and
# the stub alone would already be a live embedding row. Episodic and profile rows are never
# embedded (is_embedded()): a missing embedding row is their normal state. Under FINAL the
# version is the head's: a key whose head is younger than the grace is left alone, whatever
# the age of its older versions.
_ORPHAN_HEAD_WHERE = """m.tombstoned_at IS NULL
          AND m.sensitivity != 'high'
          AND m.memory_type NOT IN {unsearchable:Array(String)}
          AND m.version <= {cutoff:UInt64}"""

_ORPHAN_JOIN_ON = """m.org        = e.org
        AND m.namespace  = e.namespace
        AND m.agent      = e.agent
        AND m.user_id    = e.user_id
        AND m.session_id = e.session_id
        AND m.memory_key = e.memory_key"""


def _orphan_params(batch_size: int) -> dict[str, Any]:
    return {
        "lim": int(batch_size),
        "cutoff": in_flight_cutoff(next_version()),
        "unsearchable": sorted(NON_SEARCHABLE_TYPES),
    }


async def find_memories_without_embedding_rows(
    *,
    batch_size: int,
    embedding_model: str,
    since_seconds: int,
    org_filter: str | None = None,
    namespace_filter: str | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Live memories created in the last `since_seconds` whose key holds no live
    `memory_embeddings` row of their text: unfindable by search, or found by another
    text's vector. The worker runs it on every pass; `find_orphans_in_slice` walks the
    older memories. The recent-namespace set is read without FINAL: a version row of any
    age names the namespace, and a superset there only widens the pruned side.

    It returns a memory whose key holds no live embedding row, and one whose live rows in
    the served slot (scope `private`, under `embedding_model`) none carry the head's
    content hash: search serves that key by the vector and excerpt of another text.

    Only a head written more than the grace ago is an orphan (`in_flight_cutoff`): a
    write between its memory insert and its embedding insert reads the same as one that
    lost the second, and a stub for it would land at the version of the vector the
    writer is about to store, with a fill above it that carries no conflict mark. The
    predicate is on the head's version, the writer's clock, in both reads; a rewrite of a
    key carries `created_at` forward. A delivery of the Postgres authority publishes a
    revision at any age: a head whose search document one still owes is no orphan either
    (`_not_owed_a_document`).

    Distinct from `find_embedding_stubs`, which returns rows with
    `embedding_dim = 0`: those are queued and the worker drains them. These have no
    row to queue, so nothing would ever pick them up: stored, permanently
    unsearchable, while the embed backlog reads 0.

    The repair, not the path: a writer that stores a memory without its vector queues
    the stub itself (`queue_for_embedding`), and a write that failed between its memory
    insert and its stub is found here. The worker turns these into ordinary stubs
    (`queue_heads_for_embedding`) and the existing embed loop does the rest.
    """
    ch = ch or _default_client()
    extra_where = ""
    params = _orphan_params(batch_size)
    if org_filter is not None:
        extra_where += " AND m.org = {org_filter:String}"
        params["org_filter"] = org_filter
    if namespace_filter is not None:
        extra_where += " AND m.namespace = {ns_filter:String}"
        params["ns_filter"] = namespace_filter
    # Two reads. Under FINAL every selected column of every row is read, so phase 1 joins
    # the sort keys only and phase 2 reads the full rows of the few keys that came back,
    # pruned by the primary index. `length(value) > 0` moves to phase 2: it would have
    # forced the value column into phase 1. The left side is the memories of the window
    # and the right side only the embedding keys of the namespaces they live in: the
    # primary index prunes the rest (2.5 MB for a ten-minute window).
    #
    # The right side is the served slot alone, each row with the hash of the text it
    # mirrors, and the join compares that hash with the head's (loom.memory pads its own
    # with zero bytes): a key whose served slot holds another text's row, or none beside
    # a row of another scope or model, comes back with the orphans. The hash columns are
    # read for every row of the recent namespaces: 21 MB against 8 MB for one namespace
    # of 100,000 memories and as many vectors.
    orphan_keys = await ch.query_all(
        f"""
        WITH recent AS (
            SELECT DISTINCT org, namespace
            FROM loom.memory
            WHERE created_at > now() - toIntervalSecond({{since_s:UInt32}})
              AND tombstoned_at IS NULL
        )
        SELECT m.org, m.namespace, m.agent, m.user_id, m.session_id, m.memory_key
        FROM loom.memory AS m FINAL
        LEFT ANTI JOIN (
            SELECT org, namespace, agent, user_id, session_id, memory_key, content_sha256
            FROM loom.memory_embeddings FINAL
            WHERE tombstoned_at IS NULL AND (org, namespace) IN recent
              AND scope = 'private' AND embedding_model = {{model:String}}
        ) AS e
        ON  {_ORPHAN_JOIN_ON}
        AND toStringCutToZero(m.content_sha256) = e.content_sha256
        WHERE {_ORPHAN_HEAD_WHERE}
          AND (m.org, m.namespace) IN recent
          AND m.created_at > now() - toIntervalSecond({{since_s:UInt32}})
          {extra_where}
        ORDER BY m.created_at ASC
        LIMIT {{cand_lim:UInt32}}
        """,
        params={
            **params,
            "since_s": int(since_seconds),
            "model": embedding_model,
            "cand_lim": int(batch_size) * 2,
        },
    )
    # The window belongs to phase 1 only: `recent` is a CTE of that statement, and
    # phase 2 addresses exact keys.
    return await _orphan_heads(ch, orphan_keys, params, extra_where)


class SliceOrphans(NamedTuple):
    """The heads an orphan scan of one slice returned, and the key it stopped at when it
    found more than one batch of orphans (None when it read the slice to its end)."""

    heads: list[dict[str, Any]]
    stopped_at: Key | None


async def find_orphans_in_slice(
    *,
    batch_size: int,
    key_slice: KeySlice,
    namespace_filter: str | None = None,
    ch: _CHClient | None = None,
) -> SliceOrphans:
    """Live memories of `key_slice` whose key holds no live `memory_embeddings` row, at
    most `batch_size` of them, the first in key order: one step of the embedding worker's
    walk over the memories its window does not cover. The join is on the identity
    alone, so a vector of other text under an older memory stays until the key is written
    again or `memory.reindex` replaces it. The grace, the owed documents and phase 2 are
    those of `find_memories_without_embedding_rows`.

    Both sides name the slice's org and its key range, so the primary index prunes them
    to the slice: the embedding side to the slice's keys under each scope and model."""
    ch = ch or _default_client()
    params = _orphan_params(batch_size)
    left = slice_where(key_slice, params, alias="m.")
    right = slice_where(key_slice, params)
    extra_where = ""
    if namespace_filter is not None:
        extra_where = " AND m.namespace = {ns_filter:String}"
        params["ns_filter"] = namespace_filter
    orphan_keys = await ch.query_all(
        f"""
        SELECT m.org, m.namespace, m.agent, m.user_id, m.session_id, m.memory_key
        FROM loom.memory AS m FINAL
        LEFT ANTI JOIN (
            SELECT org, namespace, agent, user_id, session_id, memory_key
            FROM loom.memory_embeddings FINAL
            WHERE tombstoned_at IS NULL{right}
        ) AS e
        ON  {_ORPHAN_JOIN_ON}
        WHERE {_ORPHAN_HEAD_WHERE}{left}{extra_where}
        ORDER BY m.namespace, m.agent, m.user_id, m.session_id, m.memory_key
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )
    # A full batch may leave orphans further on in the slice: the next step starts
    # after the last key read.
    stopped_at = key_of(orphan_keys[-1]) if len(orphan_keys) >= int(batch_size) else None
    heads = await _orphan_heads(ch, orphan_keys, params, extra_where)
    return SliceOrphans(heads, stopped_at)


async def _orphan_heads(
    ch: _CHClient, orphan_keys: list[dict[str, Any]], params: dict[str, Any], extra_where: str
) -> list[dict[str, Any]]:
    """Phase 2 of an orphan scan: the full head rows of the keys phase 1 found, oldest
    first, less those a delivery still owes a document. The memory row's version rides
    along as the stub's: a 'high' write that lands after this read fences above it, so the
    stub (and its fill at + 1) stays hidden. The cutoff again: a key rewritten since phase
    1 has a head in flight."""
    if not orphan_keys:
        return []
    keys = [
        (
            str(r["org"]),
            str(r["namespace"]),
            str(r["agent"]),
            str(r["user_id"]),
            str(r["session_id"]),
            str(r["memory_key"]),
        )
        for r in orphan_keys
    ]
    used = ("lim", "cutoff", "org_filter", "ns_filter")
    heads = await query_all_sliced(
        ch,
        f"""
        SELECT {_EMBEDDING_MIRROR_COLUMNS}, m.version AS version
        FROM loom.memory AS m FINAL
        WHERE (m.org, m.namespace, m.agent, m.user_id, m.session_id, m.memory_key)
              IN {{keys:Array(Tuple(String, String, String, String, String, String))}}
          AND m.tombstoned_at IS NULL
          AND m.sensitivity != 'high'
          AND length(m.value) > 0
          AND m.version <= {{cutoff:UInt64}}
          {extra_where}
        ORDER BY m.created_at ASC
        LIMIT {{lim:UInt32}}
        """,
        {**{k: v for k, v in params.items() if k in used}, "keys": keys},
        "keys",
    )
    # A form field of keys at a time, each its own oldest: the oldest of them all.
    _oldest_first(heads)
    return await _not_owed_a_document(heads[: params["lim"]])


async def _not_owed_a_document(heads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The orphan scan's heads less those a delivery of the Postgres authority still owes
    a search document (`pg_memory.keys_owed_document`); all of them on the ClickHouse
    authority. A delivery stores a revision's memory row, embeds its text, then stores
    its document, however long ago the revision's version was drawn: the grace does not
    cover it, and a stub between the two inserts is filled above that document, without
    the conflict mark it carries. Read after the scan: a document stored since is found
    by the queue's own keyed read (`queue_heads_for_embedding`)."""
    from server.memory.store import pg_memory

    if not heads or not pg.enabled():
        return heads
    owed = await pg_memory.keys_owed_document([identity_key(h) for h in heads])
    return [h for h in heads if identity_key(h) not in owed]


async def memory_mirror_rows_for_keys(
    keys: list[tuple[str, str, str, str, str, str]],
    *,
    ch: _CHClient | None = None,
    sequential: bool = False,
) -> list[dict[str, Any]]:
    """The live, embeddable memory rows of the given identity keys as embedding-mirror
    rows (`_EMBEDDING_MIRROR_COLUMNS` plus `version`): what a stub for the embed worker
    is built from, a form field of keys a statement."""
    ch = ch or _default_client()
    return await query_all_sliced(
        ch,
        f"""
        SELECT {_EMBEDDING_MIRROR_COLUMNS}, m.version AS version
        FROM loom.memory AS m FINAL
        WHERE (m.org, m.namespace, m.agent, m.user_id, m.session_id, m.memory_key)
              IN {{keys:Array(Tuple(String, String, String, String, String, String))}}
          AND m.tombstoned_at IS NULL
          AND m.sensitivity != 'high'
          AND m.memory_type NOT IN {{unsearchable:Array(String)}}
          AND length(m.value) > 0
        {_SEQUENTIAL if sequential else ""}
        """,
        {"keys": [tuple(k) for k in keys], "unsearchable": sorted(NON_SEARCHABLE_TYPES)},
        "keys",
    )


def entity_vectors_live_sql() -> str:
    """Live entity_vectors rows for a batch of dead keys in one namespace.
    `FINAL` so an already re-emitted tombstone is not selected again; every
    column, because the re-emit must carry the sort key and the vector."""
    return """
        SELECT * FROM loom.entity_vectors FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND memory_key IN {keys:Array(String)}
          AND tombstoned_at IS NULL
    """
