"""The statements of a read of memory at a past record time or about a world time.

Content comes from `loom.memory_versions` alone: the versions of a key at or below a
record bound (`versions_at`) and one aggregate row over the key's whole range. The head
of the key is read only to decide whether its history may be served, in the statement
that reads the aggregate (`bounds_and_heads`). Every statement is bounded to the caller's
read scope and binds every value.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.core import pg
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.identity.domain.read_scope import ReadFilters, row_in_read_scope, scope_and
from server.memory.store import pg_memory
from server.memory.store.rows import MemoryRow, _hydrate
from server.memory.store.sql import _MEMORY_FINAL_PROJECTION

# not a setting: the most versions of one key the rule walks; a key with more is reported
# as cut when the walk runs off them
VERSIONS_PER_KEY = 256

# not a setting: the most namespaces one id's history is looked up in. The caller's reach
# is checked on each after the statement, so an id held by this many or more answers as
# one held by none: a cut list could leave out the namespace the caller reaches, or a
# second one it reaches
NAMESPACES_PER_ID = 16

# (agent, user_id, session_id, memory_key): one key of a namespace.
KeyId = tuple[str, str, str, str]
_KEY_COLS = "agent, user_id, session_id, memory_key"
# Where a statement takes the caller's read scope.
_SCOPE = "/*scope*/"

_VERSION_PROJECTION = _MEMORY_FINAL_PROJECTION.replace(
    "FROM loom.memory FINAL", "FROM loom.memory_versions FINAL"
)

# The versions at or below the record bound, newest first: a primary-key range per key.
# Every predicate is on the sort key, so PREWHERE reads the value columns of the
# matching rows only.
_VERSIONS_SQL = (
    _VERSION_PROJECTION
    + """
        PREWHERE org = {org:String} AND namespace = {ns:String}
          AND (agent, user_id, session_id, memory_key)
              IN {ids:Array(Tuple(String, String, String, String))}/*scope*/
          AND version <= {k:UInt64}
        ORDER BY version DESC
        LIMIT {per_key:UInt32} BY agent, user_id, session_id, memory_key
        """
)

# One row per key over its whole range, with no value column. `first_write` is the
# first write of the key's earliest retained life: a key deleted and written again
# carries a later `created_at` on its later versions. The two NULL columns are the
# head leg's, under names of their own: a select alias shadows the column of its name,
# and `tombstoned_at` here would make `last_delete` count nothing.
_BOUNDS_SQL = """
        SELECT 0 AS head, agent, user_id, session_id, memory_key,
               max(version) AS newest,
               maxIf(version, tombstoned_at IS NOT NULL) AS last_delete,
               minIf(version, version > {k:UInt64}) AS next_above,
               max(sensitivity = 'high') AS high,
               maxIf(version, startsWith(redaction_reason, 'expired:anonymize'))
                   AS anonymized_through,
               min(created_at) AS first_write,
               argMax((toStringCutToZero(content_sha256), status), version) AS newest_state,
               NULL AS head_tombstoned_at, NULL AS head_expires_at
        FROM loom.memory_versions
        WHERE org = {org:String} AND namespace = {ns:String}
          AND (agent, user_id, session_id, memory_key)
              IN {ids:Array(Tuple(String, String, String, String))}/*scope*/
        GROUP BY agent, user_id, session_id, memory_key
        """

# The head of each key, which decides whether its history may be served, in the columns
# of the bounds leg: `newest` is the head's version and `first_write` its `created_at`.
_HEADS_LEG_SQL = """
        UNION ALL
        SELECT 1 AS head, agent, user_id, session_id, memory_key,
               version AS newest, 0 AS last_delete, 0 AS next_above, 0 AS high,
               0 AS anonymized_through, created_at AS first_write,
               ('', '') AS newest_state, tombstoned_at, expires_at
        FROM loom.memory FINAL
        PREWHERE org = {org:String} AND namespace = {ns:String}
          AND (agent, user_id, session_id, memory_key)
              IN {ids:Array(Tuple(String, String, String, String))}/*scope*/
        """


@dataclass(frozen=True, slots=True)
class KeyBounds:
    """What the history holds for one key over its whole range."""

    newest: int
    # The newest delete of the key, the newest version an expiry anonymized, and the
    # first version above the record bound; None when there is none.
    last_delete: int | None
    next_above: int | None
    anonymized_through: int | None
    # Any version of the key is labelled `high`.
    high: bool
    first_write: datetime
    # The content hash and status of the key's newest version.
    newest_sha256: str
    newest_status: str


@dataclass(frozen=True, slots=True)
class Head:
    """The head of one key, as the head check reads it."""

    version: int
    tombstoned_at: datetime | None
    expires_at: datetime | None
    created_at: datetime


def _key_id(row: Any) -> KeyId:
    return (
        str(row["agent"]),
        str(row["user_id"]),
        str(row["session_id"]),
        str(row["memory_key"]),
    )


def _base(org: str, namespace: str, ids: Sequence[KeyId]) -> dict[str, Any]:
    return {"org": org, "ns": namespace, "ids": [tuple(i) for i in ids]}


async def versions_at(
    org: str,
    namespace: str,
    ids: Sequence[KeyId],
    record_ns: int,
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> dict[KeyId, list[MemoryRow]]:
    """Each key's versions at or below `record_ns`, newest first, at most
    `VERSIONS_PER_KEY` of them; a key with none is absent."""
    if not ids:
        return {}
    ch = ch or _default_client()
    params = {**_base(org, namespace, ids), "k": int(record_ns), "per_key": VERSIONS_PER_KEY}
    sql = _VERSIONS_SQL.replace(_SCOPE, scope_and(scope, params))
    out: dict[KeyId, list[MemoryRow]] = {}
    for r in await query_all_sliced(ch, sql, params, "ids"):
        out.setdefault(_key_id(r), []).append(_hydrate(r))
    return out


def _key_bounds(r: Any) -> KeyBounds:
    sha, status = r["newest_state"]
    return KeyBounds(
        newest=int(r["newest"]),
        # maxIf and minIf answer 0 when no row matched
        last_delete=int(r["last_delete"]) or None,
        next_above=int(r["next_above"]) or None,
        anonymized_through=int(r["anonymized_through"]) or None,
        high=bool(r["high"]),
        first_write=r["first_write"],
        newest_sha256=str(sha),
        newest_status=str(status),
    )


def _head(r: Any) -> Head:
    return Head(
        version=int(r["newest"]),
        tombstoned_at=r["head_tombstoned_at"],
        expires_at=r["head_expires_at"],
        created_at=r["first_write"],
    )


async def _bounds(
    ch: _CHClient,
    org: str,
    namespace: str,
    ids: Sequence[KeyId],
    record_ns: int,
    scope: ReadFilters,
) -> dict[KeyId, KeyBounds]:
    params = {**_base(org, namespace, ids), "k": int(record_ns)}
    sql = _BOUNDS_SQL.replace(_SCOPE, scope_and(scope, params))
    return {_key_id(r): _key_bounds(r) for r in await query_all_sliced(ch, sql, params, "ids")}


async def _authority_heads(
    org: str, namespace: str, ids: Sequence[KeyId], scope: ReadFilters
) -> dict[KeyId, Head]:
    """The Postgres authority's heads. Its read is by exact key and applies no read
    scope, so a head outside `scope` is dropped here."""
    found = await pg_memory.heads_by_keys(
        [(org, namespace, *i) for i in ids], include_tombstoned=True
    )
    out: dict[KeyId, Head] = {}
    for key, raw in found.items():
        row = _hydrate(raw)
        if row_in_read_scope(scope, row.user_id, row.session_id):
            out[key[2:]] = Head(int(row.version), row.tombstoned_at, row.expires_at, row.created_at)
    return out


async def bounds_and_heads(
    org: str,
    namespace: str,
    ids: Sequence[KeyId],
    record_ns: int,
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> tuple[dict[KeyId, KeyBounds], dict[KeyId, Head]]:
    """`KeyBounds` of each key the history holds a version of, and the head of each key,
    a deleted one too; a key with no head row has no head. One statement reads both.
    Under the Postgres authority the heads are the authority's, read apart."""
    if not ids:
        return {}, {}
    ch = ch or _default_client()
    if pg.enabled():
        return (
            await _bounds(ch, org, namespace, ids, record_ns, scope),
            await _authority_heads(org, namespace, ids, scope),
        )
    params = {**_base(org, namespace, ids), "k": int(record_ns)}
    sql = (_BOUNDS_SQL + _HEADS_LEG_SQL).replace(_SCOPE, scope_and(scope, params))
    bounds: dict[KeyId, KeyBounds] = {}
    heads: dict[KeyId, Head] = {}
    for r in await query_all_sliced(ch, sql, params, "ids"):
        if int(r["head"]):
            heads[_key_id(r)] = _head(r)
        else:
            bounds[_key_id(r)] = _key_bounds(r)
    return bounds, heads


async def holders_at(
    org: str,
    namespace: str,
    memory_keys: Sequence[str],
    record_ns: int,
    *,
    user_id: str | None,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> dict[str, KeyId]:
    """For each key, the identity in the namespace that holds its newest version at or
    below `record_ns`: the lookup a read by key widens to when the exact identity holds
    none. `user_id` keeps it to one user's rows; None reads every identity in scope."""
    if not memory_keys:
        return {}
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "keys": list(memory_keys),
        "k": int(record_ns),
    }
    user_clause = ""
    if user_id is not None:
        user_clause = " AND user_id = {uid:String}"
        params["uid"] = user_id
    rows = await query_all_sliced(
        ch,
        f"""
        SELECT memory_key, argMax((agent, user_id, session_id), version) AS holder
        FROM loom.memory_versions
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND memory_key IN {{keys:Array(String)}}{user_clause}{scope_and(scope, params)}
          AND version <= {{k:UInt64}}
        GROUP BY memory_key
        """,
        params,
        "keys",
    )
    out: dict[str, KeyId] = {}
    for r in rows:
        agent, user, session = (str(p) for p in r["holder"])
        out[str(r["memory_key"])] = (agent, user, session, str(r["memory_key"]))
    return out


async def before_retained_history(
    org: str,
    namespace: str,
    record_ns: int,
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> bool:
    """Whether `record_ns` is before every version the namespace's history holds inside
    `scope`; False for a history that holds none. The first statement reads in key order
    up to the first key that held a version by the bound: one granule for a recent time,
    and up to the namespace's whole version range for a time near the start of its
    history or before it. One thread and one granule per block, so the statement stops
    after the block that holds the first match. A caller that has read a version at or
    below the bound inside `scope` knows the answer is False and does not call this."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ns": namespace, "k": int(record_ns)}
    held = f"""
        SELECT 1 AS held
        FROM loom.memory_versions
        WHERE org = {{org:String}} AND namespace = {{ns:String}}{scope_and(scope, params)}"""
    first = " LIMIT 1 SETTINGS max_threads = 1, max_block_size = 8192"
    if await ch.query_one(held + " AND version <= {k:UInt64}" + first, params=params):
        return False
    del params["k"]
    return await ch.query_one(held + first, params=params) is not None


async def key_of_id(
    org: str,
    namespace: str,
    memory_id: str,
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> KeyId | None:
    """The key in `namespace` whose newest version under `memory_id` is the newest of
    the id there, found by the id's skip index; None when the history holds none in
    scope."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ns": namespace, "mid": memory_id}
    row = await ch.query_one(
        f"""
        SELECT {_KEY_COLS}
        FROM loom.memory_versions
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND memory_id = {{mid:UUID}}{scope_and(scope, params)}
        ORDER BY version DESC
        LIMIT 1
        """,
        params=params,
    )
    return None if row is None else _key_id(row)


async def namespaces_of_id(org: str, memory_id: str, *, ch: _CHClient | None = None) -> list[str]:
    """The namespaces of `org` whose history holds a version under `memory_id`: where a
    read of the past looks for an id that has no live head. Empty when the id is held
    by `NAMESPACES_PER_ID` namespaces or more: the list would be cut, and the read
    answers as for an id held by none."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        """
        SELECT DISTINCT namespace
        FROM loom.memory_versions
        WHERE org = {org:String} AND memory_id = {mid:UUID}
        ORDER BY namespace
        LIMIT {cap:UInt32}
        """,
        params={"org": org, "mid": memory_id, "cap": NAMESPACES_PER_ID},
    )
    if len(rows) >= NAMESPACES_PER_ID:
        return []
    return [str(r["namespace"]) for r in rows]
