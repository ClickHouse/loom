"""The version reads of the upstream rule (`server.memory.domain.upstream`).

`ladder_versions` reads, for a list of keys, every identity's newest versions with the
columns the rule reads and no value: the identities holding each key from
`loom.memory_versions`' `by_key` projection, then their versions by full sort-key prefix,
as `past_time.ladder` does. The value of a version is read only where two hashes differ
(`past_time.version_rows`). Under the Postgres authority `pg_head_versions` reads the
heads the history must hold for the read to be caught up. `keys_of_ids` finds the key a
row named by id is stored at: where a moved row went.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from uuid import UUID

from server.core import pg
from server.core.datetimes import as_aware_utc
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.identity.domain.read_scope import ReadFilters, scope_and
from server.memory.domain import code_change
from server.memory.domain.delete_marks import AMEND_TRACE, MOVE_MARK, moved_from
from server.memory.domain.upstream import Version
from server.memory.store import pg_memory
from server.memory.store.past_time import LADDER_VERSIONS, KeyId
from server.memory.store.rows import version_time

_SCOPE = "/*scope*/"

# `past_time._LADDER_SQL` with the columns the rule reads. The move marker is cut out of
# the trace here, so no trace leaves the server; a `memory.amend` correction is flagged.
_LADDER_VERSIONS_SQL = """
        SELECT agent, user_id, session_id, memory_key, toString(memory_id) AS memory_id,
               version, toString(status) AS status,
               toStringCutToZero(content_sha256) AS sha256, actor, memory_type,
               tombstoned_at, invalid_at, expires_at, valid_to, on_expire, superseded_by,
               duplicate_of, verified_by, verified_at, verified_sha256, redacted_at,
               redaction_reason, pinned, lock_mode, lock_until,
               startsWith(source_trace, {amend:String}) AS correction,
               if(position(source_trace, {marker:String}) > 0,
                  substring(source_trace,
                            position(source_trace, {marker:String}) + length({marker:String})),
                  '') AS moved
        FROM loom.memory_versions FINAL
        PREWHERE org = {org:String} AND namespace = {ns:String}
          AND (agent, user_id, session_id, memory_key) IN (
              SELECT agent, user_id, session_id, memory_key
              FROM loom.memory_versions
              WHERE org = {org:String} AND namespace = {ns:String}
                AND memory_key IN {keys:Array(String)}/*scope*/
          )/*scope*/
        ORDER BY memory_key, version DESC
        LIMIT {per:UInt32} BY agent, user_id, session_id, memory_key
        """


def _version(r: dict[str, Any]) -> Version:
    sha = str(r["sha256"])
    return Version(
        memory_key=str(r["memory_key"]),
        memory_id=str(r["memory_id"]),
        agent=str(r["agent"]),
        user_id=str(r["user_id"]),
        session_id=str(r["session_id"]),
        version=int(r["version"]),
        stamped_at=as_aware_utc(version_time(int(r["version"]))),
        status=str(r["status"]),
        content_sha256=sha,
        actor=str(r["actor"] or ""),
        memory_type=str(r["memory_type"] or ""),
        tombstoned_at=as_aware_utc(r["tombstoned_at"]),
        invalid_at=as_aware_utc(r["invalid_at"]),
        expires_at=as_aware_utc(r["expires_at"]),
        valid_to=as_aware_utc(r["valid_to"]),
        on_expire=str(r["on_expire"] or ""),
        superseded_by=str(r["superseded_by"] or ""),
        duplicate_of=str(r["duplicate_of"] or ""),
        verified_by=str(r["verified_by"] or ""),
        verified_at=as_aware_utc(r["verified_at"]),
        verified_sha256=str(r["verified_sha256"] or ""),
        redacted_at=as_aware_utc(r["redacted_at"]),
        redaction_reason=str(r["redaction_reason"] or ""),
        moved_from=moved_from(MOVE_MARK + r["moved"]) if r["moved"] else None,
        correction=bool(r["correction"]),
        held=code_change.held(r | {"sha": sha}),
    )


async def ladder_versions(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> tuple[dict[str, list[Version]], set[KeyId]]:
    """The versions of each of `keys` inside `scope`, every identity's newest
    `LADDER_VERSIONS`, with no value; and the identities whose list of a key was cut,
    so a version older than its oldest listed one may be held. A key the history holds
    no version of maps to an empty list."""
    out: dict[str, list[Version]] = {k: [] for k in keys}
    if not keys:
        return out, set()
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "keys": sorted(set(keys)),
        "per": LADDER_VERSIONS + 1,
        "amend": AMEND_TRACE,
        "marker": MOVE_MARK,
    }
    sql = _LADDER_VERSIONS_SQL.replace(_SCOPE, scope_and(scope, params))
    listed: dict[KeyId, int] = {}
    cut: set[KeyId] = set()
    for r in await query_all_sliced(ch or _default_client(), sql, params, "keys"):
        key_id: KeyId = (str(r["agent"]), str(r["user_id"]), str(r["session_id"]), r["memory_key"])
        if listed.get(key_id, 0) >= LADDER_VERSIONS:
            cut.add(key_id)
            continue
        listed[key_id] = listed.get(key_id, 0) + 1
        out.setdefault(key_id[3], []).append(_version(r))
    return out, cut


async def pg_head_versions(
    org: str, namespace: str, keys: Sequence[str], *, scope: ReadFilters
) -> dict[KeyId, tuple[str, int]]:
    """Under the Postgres authority, the `(memory_id, version)` of each head at `keys`
    inside `scope`, by identity and key; empty under ClickHouse."""
    if not pg.enabled():
        return {}
    rows = await pg_memory.head_versions_at_keys(org, namespace, keys, scope=scope)
    return {
        (str(r["agent"]), str(r["user_id"]), str(r["session_id"]), str(r["memory_key"])): (
            str(r["memory_id"]),
            int(r["version"]),
        )
        for r in rows
    }


# The key each of a list of row ids is stored at: `memory_id` has a bloom filter index.
_ID_KEYS_SQL = """
        SELECT DISTINCT toString(memory_id) AS id, memory_key
        FROM loom.memory
        WHERE org = {org:String} AND namespace = {ns:String}
          AND memory_id IN {ids:Array(UUID)}/*scope*/
        """


async def keys_of_ids(
    org: str,
    namespace: str,
    ids: Sequence[str],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> dict[str, str]:
    """The key each of `ids` is stored at inside `scope`, deleted rows included; an id no
    row in scope holds is absent."""
    wanted = sorted({str(UUID(i)) for i in ids})
    if not wanted:
        return {}
    params: dict[str, Any] = {"org": org, "ns": namespace, "ids": wanted}
    sql = _ID_KEYS_SQL.replace(_SCOPE, scope_and(scope, params))
    rows = await query_all_sliced(ch or _default_client(), sql, params, "ids")
    return {str(r["id"]): str(r["memory_key"]) for r in rows}
