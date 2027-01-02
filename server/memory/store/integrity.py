"""Row-level integrity invariants of the memory plane.

Five statements `loom integrity-repair` counts and lists by. The
`loom.integrity.*` gauges read the integrity census, which counts the same
rows a slice at a time with a statement of its own
(`observability/integrity_census.py`); an integration test holds a finished
walk's totals equal to these statements' counts.

* **dim-0 with a vector** — a `memory_embeddings` row whose `embedding` holds
  a vector while `embedding_dim = 0`. `embedding_dim > 0` is a predicate on
  every search leg (`memory/domain/search_sql.py`, `memory_search/`), so the
  row is stored, embedded, and never returned. A re-emit that carries the
  vector and defaults the dim produces one. The repair re-emits each with
  `embedding_dim = length(embedding)` — a new RMT version, never a mutation.
* **tombstone / status drift** — a `loom.memory` row with `tombstoned_at`
  set and `status != 'tombstoned'`. Readers key on `tombstoned_at`, so the
  row is dead; the status column says otherwise to everything that groups
  or filters by it. An `ALTER UPDATE` tombstone (`memory.clear`) leaves a
  row in this state.
* **active past `valid_to`** — an `active` row whose own stated validity
  ended and nothing retired it. Reported, not repaired: the right successor
  state is the temporal plane's call (valid_to semantics), not a blanket
  status flip.
* **high with an embedding** — a live `sensitivity = 'high'` memory with a
  live `memory_embeddings` row. A `high` row is never embedded; the
  sensitivity sweep tombstones such an embedding row.
* **high with a chunk** — a live `sensitivity = 'high'` memory whose writer has a
  live chunk of the key's long value in `memory_chunks`. A `high` value is cut
  into no chunk and a `high` write retires the key's chunks; the sensitivity
  sweep retires such a chunk.

`loom integrity-repair` also lists the authored links that end at a memory that is gone
(`dangling_links`). That is no invariant: deleting a memory leaves its links in place, so
the list is above 0 on ordinary data, and no gauge or exit code reads it.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from server.core import label_scope, naming, request_work
from server.core.repo_base import _CHClient, _default_client
from server.memory.domain.set_chunk_session import SESSION_PREFIX

# Rows search can never return: a vector is present, the dim says none. The length test
# reads the size subcolumn, not the vector.
DIM0_WITH_VECTOR_SQL = """
SELECT org, namespace, agent, user_id, session_id, memory_key, embedding_model,
       embedding.size0 AS vector_len
FROM loom.memory_embeddings FINAL
WHERE tombstoned_at IS NULL AND embedding_dim = 0 AND embedding.size0 > 0
"""

# Dead by tombstoned_at, alive by status.
TOMBSTONE_STATUS_DRIFT_SQL = """
SELECT org, namespace, memory_key, status, tombstoned_at
FROM loom.memory FINAL
WHERE tombstoned_at IS NOT NULL AND status != 'tombstoned'
"""

# Still active after its own end date.
ACTIVE_PAST_VALID_TO_SQL = """
SELECT org, namespace, memory_key, valid_to
FROM loom.memory FINAL
WHERE tombstoned_at IS NULL AND status = 'active'
  AND valid_to IS NOT NULL AND valid_to < now()
"""

# The sensitivity invariant as a count: a live `high` row with a live
# embedding row. `high` rows are never embedded; the embedding worker's
# missing-row reconcile is the path most likely to break this (it would
# re-embed a `high` row right after the sweep tombstoned its embedding).
HIGH_WITH_EMBEDDING_SQL = """
SELECT m.org AS org, m.namespace AS namespace, m.agent AS agent, m.user_id AS user_id,
       m.session_id AS session_id, m.memory_key AS memory_key, m.version AS version
FROM (SELECT org, namespace, agent, user_id, session_id, memory_key, version
      FROM loom.memory FINAL
      WHERE tombstoned_at IS NULL AND sensitivity = 'high') AS m
INNER JOIN (SELECT org, namespace, agent, user_id, session_id, memory_key
            FROM loom.memory_embeddings FINAL
            WHERE tombstoned_at IS NULL) AS e
  ON m.org = e.org AND m.namespace = e.namespace AND m.agent = e.agent
     AND m.user_id = e.user_id AND m.session_id = e.session_id
     AND m.memory_key = e.memory_key
"""


def _scope(org: str | None, namespace: str | None) -> tuple[str, dict[str, Any]]:
    where = ""
    params: dict[str, Any] = {}
    if org:
        where += " AND org = {org:String}"
        params["org"] = org
    if namespace:
        where += " AND namespace = {ns:String}"
        params["ns"] = namespace
    return where, params


def high_with_chunk_sql(*, org: str | None = None, namespace: str | None = None) -> str:
    """The live `high` rows whose own writer has a live chunk of the key's long value, one
    row a head whatever number of chunks it has, in `org` and `namespace` (None: every
    one). The chunk is the head's writer's: its `agent` and `user_id` are the head's, so a
    chunk another writer of the key stored lists no head. Both are compared as stored, so
    a chunk stored with `-` lists a head stored with `-` alone, though the retirement of
    any user's row of the key takes it (`set_chunks._key_chunks`).

    The chunks are read by their sort key's prefix, in the chunk sessions of the keys that
    hold a `high` version (`set_chunk_session_id`: one session a key, which every writer
    of the key shares): without FINAL that is every key with a live `high` head and more.
    The head read and both subqueries name the scope (`{org:String}`, `{ns:String}`), so a
    scoped statement reads its scope's rows of each table; a condition outside the
    statement reaches neither subquery."""
    scope, _params = _scope(org, namespace)
    return f"""
SELECT org, namespace, agent, user_id, session_id, memory_key, version
FROM loom.memory FINAL
WHERE tombstoned_at IS NULL AND sensitivity = 'high'{scope}
  AND (org, namespace, agent, user_id, memory_key) IN (
      SELECT org, namespace, agent, user_id, parent_memory_key
      FROM loom.memory_chunks FINAL
      WHERE tombstoned_at IS NULL{scope}
        AND session_id = concat('{SESSION_PREFIX}', parent_memory_key)
        AND (org, namespace, session_id) IN (
            SELECT org, namespace, concat('{SESSION_PREFIX}', memory_key)
            FROM loom.memory
            WHERE sensitivity = 'high'{scope}))
"""


# The chunk invariant over every org, as the five counts embed it.
HIGH_WITH_CHUNK_SQL = high_with_chunk_sql()

GAUGES: tuple[str, ...] = (
    "dim0_with_vector",
    "tombstone_status_drift",
    "active_past_valid_to",
    "high_with_embedding",
    "high_with_chunk",
)


def integrity_counts_sql() -> str:
    """The five counts as one statement, which `loom integrity-repair` reads."""
    return (
        f"SELECT (SELECT count() FROM ({DIM0_WITH_VECTOR_SQL})) AS dim0_with_vector, "
        f"(SELECT count() FROM ({TOMBSTONE_STATUS_DRIFT_SQL})) AS tombstone_status_drift, "
        f"(SELECT count() FROM ({ACTIVE_PAST_VALID_TO_SQL})) AS active_past_valid_to, "
        f"(SELECT count() FROM ({HIGH_WITH_EMBEDDING_SQL})) AS high_with_embedding, "
        f"(SELECT count() FROM ({HIGH_WITH_CHUNK_SQL})) AS high_with_chunk"
    )


async def integrity_counts(*, ch: _CHClient | None = None) -> dict[str, int]:
    ch = ch or _default_client()
    row = await ch.query_one(integrity_counts_sql())
    return {k: int((row or {}).get(k) or 0) for k in GAUGES}


async def dim0_with_vector_rows(
    *,
    limit: int,
    org: str | None = None,
    namespace: str | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Every persisted column of up to `limit` dim-0-with-vector rows, so the
    repair can re-emit them whole (omitting a column lands its DEFAULT under
    FINAL). `SELECT *` excludes the MATERIALIZED lexical columns."""
    ch = ch or _default_client()
    where, params = _scope(org, namespace)
    params["lim"] = int(limit)
    return await ch.query_all(
        f"""
        SELECT * FROM loom.memory_embeddings FINAL
        WHERE tombstoned_at IS NULL AND embedding_dim = 0 AND length(embedding) > 0
          {where}
        ORDER BY org, namespace, memory_key
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )


async def repair_dim0_rows(
    rows: list[dict[str, Any]], *, ch: _CHClient | None = None, dry_run: bool = False
) -> int:
    """Re-emit each row with `embedding_dim = length(embedding)` at its version
    + 1: the vector is the truth, the dim was the omission. Returns rows
    re-emitted (or, with `dry_run`, the number that would be)."""
    from server.memory.store import (
        EMBEDDING_PERSISTED_COLS,
        build_embedding_row,
        insert_embedding_rows,
        reemit_version,
    )

    out: list[dict[str, Any]] = []
    for r in rows:
        vec = list(r.get("embedding") or [])
        if not vec:
            continue
        out.append(
            build_embedding_row(
                **(
                    {c: val for c, val in r.items() if c in EMBEDDING_PERSISTED_COLS}
                    | {"embedding": vec, "embedding_dim": len(vec), "version": reemit_version(r)}
                )
            )
        )
    if dry_run or not out:
        return len(out)
    ch = ch or _default_client()
    admitted = await insert_embedding_rows(out, ch=ch)
    from server.memory.store.embeddings import retire_copies_under_unembedded_heads

    await retire_copies_under_unembedded_heads(out, ch=ch)
    # A row that was dim 0 was never counted, and its + 1 sits under the BM25 watermark.
    from server.memory.store.bm25_stats import index_late_rows

    await index_late_rows(admitted, ch=ch)
    return len(admitted)


async def drift_sample(
    *,
    limit: int,
    org: str | None = None,
    namespace: str | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Per (org, namespace, status) counts of the tombstone/status drift, for
    the CLI's listing — where the `ALTER UPDATE` tombstones sit."""
    ch = ch or _default_client()
    where, params = _scope(org, namespace)
    params["lim"] = int(limit)
    return await ch.query_all(
        f"""
        SELECT org, namespace, status, count() AS n
        FROM loom.memory FINAL
        WHERE tombstoned_at IS NOT NULL AND status != 'tombstoned' {where}
        GROUP BY org, namespace, status
        ORDER BY n DESC
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )


# A memory row a link can still end at. A row past an `on_expire = 'demote'` end is served
# with less weight, so it is no end; a superseded or duplicate row is retired, not gone.
PRESENT_SQL = """(tombstoned_at IS NULL
        AND (expires_at IS NULL OR expires_at > now() OR on_expire = 'demote'))"""
# The row a gone one names in its place: `memory.move` can tombstone the row it moved.
_SUCCESSOR = "if(superseded_by != '', superseded_by, duplicate_of)"
# How many successors in a row are followed from a gone memory to a present one.
SUCCESSOR_HOPS = 16  # not a setting: ends the walk if stored rows name each other


def _link_scopes(org: str | None, namespace: str | None) -> tuple[str, str, dict[str, Any]]:
    """The conditions `_dangling_ctes` takes for the links and for the rows at their ends,
    and the parameters the two name."""
    edge_scope, params = _scope(org, namespace)
    row_scope = " AND org = {org:String}" if org else ""
    if namespace:
        row_scope += " AND namespace IN {names:Array(String)}"
        params["names"] = naming.key_names(namespace)
    return edge_scope, row_scope, params | {"hops": SUCCESSOR_HOPS}


def _dangling_ctes(edge_scope: str, row_scope: str) -> str:
    """The CTEs of a `WITH RECURSIVE` that judge the ends of the live links: `links`, each
    link once, and `dangling`, the keys that are gone (`dangling_links` says which)."""
    target = naming.target_sql()
    return f"""links AS (
            SELECT DISTINCT org, namespace, from_key, to_key, relation
            FROM loom.operator_edges FINAL
            WHERE tombstoned_at IS NULL {edge_scope}
        ),
        replaced AS (
            SELECT org, {target} AS target, toString(memory_id) AS id, {_SUCCESSOR} AS successor
            FROM loom.memory FINAL
            WHERE NOT {PRESENT_SQL} AND {_SUCCESSOR} != '' {row_scope}
        ),
        followed AS (
            SELECT org, target, id, 1 AS hop FROM replaced
            WHERE (org, target, successor) IN (
                SELECT org, {target}, toString(memory_id) FROM loom.memory FINAL
                WHERE {PRESENT_SQL} {row_scope}
                  AND toString(memory_id) IN (SELECT successor FROM replaced))
            UNION ALL
            SELECT r.org AS org, r.target AS target, r.id AS id, f.hop + 1 AS hop
            FROM replaced AS r INNER JOIN followed AS f
                ON r.org = f.org AND r.target = f.target AND r.successor = f.id
            WHERE f.hop < {{hops:UInt8}}
        ),
        gone AS (
            SELECT org, {target} AS target, memory_key,
                   countIf(tombstoned_at IS NULL) > 0 AS undeleted
            FROM loom.memory FINAL
            WHERE (org, target, memory_key) IN (
                SELECT org, namespace, arrayJoin([from_key, to_key]) FROM links) {row_scope}
            GROUP BY org, target, memory_key
            HAVING countIf({PRESENT_SQL} OR (org, target, toString(memory_id)) IN (
                SELECT org, target, id FROM followed)) = 0
        ),
        digests AS (
            SELECT org, {target} AS target, concat('summary:', session_id) AS digest_key
            FROM loom.session_summaries FINAL
            WHERE tombstoned_at IS NULL {row_scope}
              AND (org, target, digest_key) IN (SELECT org, target, memory_key FROM gone)
        ),
        dangling AS (
            SELECT org, target, memory_key FROM gone
            WHERE undeleted
               OR (org, target, memory_key) NOT IN (SELECT org, target, digest_key FROM digests)
        )"""


async def dangling_links(
    *,
    limit: int,
    org: str | None = None,
    namespace: str | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Per (org, namespace, relation), how many live links of `loom.operator_edges` end at
    a memory that is gone, most first: a link counts once, whoever and however many wrote
    it and whichever of its ends is gone.

    A key is gone when `loom.memory` holds rows at it, in the namespace or in its derived
    shadow, and none is present. A key no row holds is not judged: a link may name an
    entity, or a session's digest (`summary:<session>`), which another table holds. A digest
    key can also be the key of a deleted memory: with no undeleted row there, the key names
    the digest (`memory/app/link_ends.py`), and is gone only when no live digest is. An
    expired memory still holds its key. Nor is a key gone whose row names a present one in
    its place, since reads follow a link to the memory that was moved. The named row is
    looked up in the same org and namespace, its derived shadow included: two namespaces can
    hold one id, as after a snapshot restore.

    Skip indexes are off: ClickHouse would test every link's end against the ngram index
    on `memory_key`, which takes far longer than reading the keys."""
    ch = ch or _default_client()
    edge_scope, row_scope, params = _link_scopes(org, namespace)
    params["lim"] = int(limit)
    return await ch.query_all(
        f"""
        WITH RECURSIVE
        {_dangling_ctes(edge_scope, row_scope)}
        SELECT org, namespace, relation, count() AS n
        FROM links
        WHERE (org, namespace, from_key) IN (SELECT org, target, memory_key FROM dangling)
           OR (org, namespace, to_key) IN (SELECT org, target, memory_key FROM dangling)
        GROUP BY org, namespace, relation
        ORDER BY n DESC, org, namespace, relation
        LIMIT {{lim:UInt32}}
        SETTINGS use_skip_indexes = 0
        """,
        params=params,
    )


async def dangling_link_ends(
    org: str,
    namespace: str,
    *,
    statuses: Sequence[str],
    limit: int,
    ch: _CHClient | None = None,
) -> list[tuple[str, str]]:
    """Up to `limit` pairs of a key that a present memory in one of `statuses` holds and a
    key that is gone (`dangling_links`) at the other end of a live link, in key order: a
    pair once, whatever the relation, the direction and the writers of its links.

    The caller leaves out the ends the request is not served (`link_ends.unserved_ends`)
    before it shows one. A key none of whose rows, live or deleted, the request's label scope
    admits is never served, so its pairs are not read and take no place in `limit`. That is a
    part of the judgement, not the whole: the request's store figures are held back."""
    ch = ch or _default_client()
    edge_scope, row_scope, params = _link_scopes(org, namespace)
    params |= {"lim": int(limit), "statuses": list(statuses)}
    scope = await request_work.scope_and_withhold(org, [namespace])
    statement = f"""
        WITH RECURSIVE
        {_dangling_ctes(edge_scope, row_scope)},
        admitted AS (
            SELECT org, {naming.target_sql()} AS target, memory_key
            FROM loom.memory FINAL
            WHERE /*label*/ {row_scope}
              AND (org, target, memory_key) IN (
                SELECT org, namespace, arrayJoin([from_key, to_key]) FROM links)
        )
        SELECT DISTINCT tupleElement(ends, 1) AS held_key, tupleElement(ends, 2) AS gone_key
        FROM links ARRAY JOIN [(from_key, to_key), (to_key, from_key)] AS ends
        WHERE (org, namespace, gone_key) IN (SELECT org, target, memory_key FROM dangling)
          AND (org, namespace, held_key) IN (
            SELECT org, {naming.target_sql()}, memory_key FROM loom.memory FINAL
            WHERE {PRESENT_SQL} AND status IN {{statuses:Array(String)}} {row_scope})
          AND (org, namespace, held_key) IN (SELECT org, target, memory_key FROM admitted)
          AND (org, namespace, gone_key) IN (SELECT org, target, memory_key FROM admitted)
        ORDER BY held_key, gone_key
        LIMIT {{lim:UInt32}}
        SETTINGS use_skip_indexes = 0
        """
    rows = await ch.query_all(
        label_scope.fill(statement, scope, params, table="loom.memory"), params=params
    )
    return [(str(r["held_key"]), str(r["gone_key"])) for r in rows]


__all__ = [
    "ACTIVE_PAST_VALID_TO_SQL",
    "DIM0_WITH_VECTOR_SQL",
    "GAUGES",
    "HIGH_WITH_CHUNK_SQL",
    "HIGH_WITH_EMBEDDING_SQL",
    "PRESENT_SQL",
    "TOMBSTONE_STATUS_DRIFT_SQL",
    "dangling_link_ends",
    "dangling_links",
    "dim0_with_vector_rows",
    "drift_sample",
    "high_with_chunk_sql",
    "integrity_counts",
    "integrity_counts_sql",
    "repair_dim0_rows",
]
