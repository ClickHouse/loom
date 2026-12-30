"""The reads behind a person's private notes: the namespaces a person owns, whether one holds
a note about a team, the heads it holds under a note's key, every text its notes had, and
which keys a namespace holds."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from server.core import label_scope, pg, pg_registry
from server.core.ch import get_client, query_step_tag, sequential_reads
from server.core.datetimes import naive_utc_now
from server.core.naming import SENTINEL
from server.core.repo_base import query_all_sliced
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.domain.expire_reasons import MOVED_TO_TEAM
from server.memory.domain.record_kinds import PRIVATE_TO
from server.memory.store import pg_memory
from server.memory.store.reads import namespace_version
from server.memory.store.rows import read_memory_value

log = logging.getLogger(__name__)

# not a setting: rows come oldest first and the home is the first row `person_owns` passes
# (`server.memory.app.private_notes.home_of`), so the bound drops only namespaces newer
# than the home, unless this many older names have one of the prefixes but not the
# person's own form
_OWNED_MAX = 20

_OWNED_SQL = f"""
SELECT namespace, owner_email FROM loom.namespaces FINAL
WHERE org = {{org:String}} AND active AND kind = 'memory'
  AND lowerUTF8(owner_email) = {{person:String}}
  AND (arrayExists(p -> startsWith(namespace, p), {{own:Array(String)}})
       OR lowerUTF8(namespace) = {{person:String}})
ORDER BY created_at, namespace
LIMIT {_OWNED_MAX}
"""

_OWNED_PG = (
    "org = $1 AND active AND kind = 'memory' AND "
    + pg_registry.equals(pg_registry.folded("owner_email"), pg_registry.folded("$2::text"))
    + " AND (EXISTS (SELECT 1 FROM unnest($3::text[]) AS p WHERE starts_with(namespace, p)) OR "
    + f"{pg_registry.folded('namespace')} = {pg_registry.folded('$2::text')})"
)

# A person's agents each hold their own row of a key, so a key has a few heads.
_HEADS_SQL = """
SELECT toString(memory_id) AS memory_id, memory_key, agent, user_id, session_id, version, tags,
       content_sha256, status, expires_at, tombstoned_at, expire_reason, duplicate_of
FROM loom.memory FINAL
WHERE org = {org:String} AND /*label*/ AND memory_key IN {keys:Array(String)}
  AND user_id = {none:String} AND session_id = {none:String}
  AND ({dead:Bool} OR (tombstoned_at IS NULL AND (expires_at IS NULL OR expires_at > now())))
ORDER BY version DESC
LIMIT 20 BY memory_key
SETTINGS use_skip_indexes_if_final = 1, use_skip_indexes_if_final_exact_mode = 1
"""

# Any version of a note answers, a deleted one too: its list of deleted memories names it.
_TAGGED_SQL = """
SELECT 1 AS held FROM loom.memory
WHERE org = {org:String} AND /*label*/ AND has(tags, {tag:String})
LIMIT 1
"""

# Any version of any identity answers: a deleted memory's key is still its namespace's.
_KEYS_SQL = """
SELECT memory_key FROM loom.memory
WHERE org = {org:String} AND /*label*/ AND memory_key IN {keys:Array(String)}
LIMIT 1 BY memory_key
"""

# not a setting: the texts one read of a person's notes indexes inside the private echo's
# one-second wait (`private_echo._READ_S`) and its cache of 200 people; past it the oldest
# go unread, and the read logs it
_TEXTS_MAX = 20_000
# Every text of every note, deleted ones too, each with the newest version that holds it.
_TEXTS_SQL = f"""
SELECT memory_key, value, toStringCutToZero(content_sha256) AS content_sha256, version,
       expire_reason
FROM loom.memory_versions
WHERE org = {{org:String}} AND /*label*/ AND arrayExists(t -> startsWith(t, {{tag:String}}), tags)
ORDER BY version DESC
LIMIT 1 BY memory_key, content_sha256
LIMIT {_TEXTS_MAX}
"""


async def tagged(org: str, namespace: str, tag: str) -> bool:
    """Whether `namespace` ever held a memory with `tag`, as ClickHouse has it."""
    params = {"org": org, "tag": tag}
    sql = label_scope.fill(
        _TAGGED_SQL, label_scope.every_row(namespace), params, table="loom.memory"
    )
    with query_step_tag("private_tagged"):
        return bool(await get_client().query_all(sql, params=params))


async def owned_namespaces(org: str, person: str, own: Sequence[str]) -> list[dict[str, Any]]:
    """The active memory namespaces `person` (in lower case) owns whose name is theirs or
    starts with one of `own`, oldest first: `namespace` and `owner_email`."""
    if pg.enabled():
        return await pg_registry.select(
            ("namespace", "owner_email"),
            _OWNED_PG,
            org,
            person,
            list(own),
            order=("created_at", "namespace"),
            limit=_OWNED_MAX,
        )
    params = {"org": org, "person": person, "own": list(own)}
    with sequential_reads():  # a namespace another replica just provisioned
        rows: list[dict[str, Any]] = await get_client().query_all(_OWNED_SQL, params=params)
    return rows


async def heads(
    org: str, namespace: str, keys: Sequence[str], *, dead: bool = False
) -> list[dict[str, Any]]:
    """The newest version of each memory of `namespace` under `keys` that names no user and no
    session, as a private note does, newest first, current at the last commit. `dead` keeps
    the deleted and expired ones."""
    if not pg.enabled():
        params = {"org": org, "keys": list(keys), "none": SENTINEL, "dead": dead}
        sql = label_scope.fill(
            _HEADS_SQL, label_scope.every_row(namespace), params, table="loom.memory"
        )
        with query_step_tag("private_heads"), sequential_reads():
            rows: list[dict[str, Any]] = await get_client().query_all(sql, params=params)
        return rows
    now = naive_utc_now()
    found = await pg_memory.live_key_heads(
        org, namespace, keys, scope=WHOLE_NAMESPACE, deleted=dead
    )
    return sorted(
        (
            r
            for r in found
            if (r["user_id"], r["session_id"]) == (SENTINEL, SENTINEL)
            and (dead or r["expires_at"] is None or r["expires_at"] > now)
        ),
        key=lambda r: int(r["version"]),
        reverse=True,
    )


async def keys_held(org: str, namespace: str, keys: Sequence[str]) -> set[str]:
    """The keys among `keys` a memory of `namespace` has, any user's and any session's,
    deleted ones too, current at the last commit."""
    if pg.enabled():
        found = await pg_memory.live_key_heads(
            org, namespace, keys, scope=WHOLE_NAMESPACE, deleted=True
        )
        return {str(r["memory_key"]) for r in found}
    params = {"org": org, "keys": list(keys)}
    sql = label_scope.fill(_KEYS_SQL, label_scope.every_row(namespace), params, table="loom.memory")
    with query_step_tag("private_keys"), sequential_reads():
        rows = await query_all_sliced(get_client(), sql, params, "keys")
    return {str(r["memory_key"]) for r in rows}


async def newest_version(org: str, namespace: str) -> int:
    """What stands while no memory of `namespace` changes, current at the last commit."""
    if pg.enabled():
        return await pg_memory.newest_version(org, namespace)
    with sequential_reads():
        return await namespace_version(org, namespace, scope=WHOLE_NAMESPACE, label=None)


async def texts(org: str, namespace: str) -> tuple[list[tuple[str, Any]], list[Any]]:
    """The key and the value of every text a private note of `namespace` has or had, the
    newest `_TEXTS_MAX` of them, less those that moved to the team; and the values of those,
    which are the team's."""
    # Read first: a revision that lands in between is in both reads, not in neither.
    committed = (
        await pg_memory.tagged_revisions(org, namespace, PRIVATE_TO, limit=_TEXTS_MAX)
        if pg.enabled()
        else []
    )
    params = {"org": org, "tag": PRIVATE_TO}
    sql = label_scope.fill(
        _TEXTS_SQL, label_scope.every_row(namespace), params, table="loom.memory_versions"
    )
    with query_step_tag("private_echo"), sequential_reads():
        rows: list[dict[str, Any]] = await get_client().query_all(sql, params=params)
    if len(rows) >= _TEXTS_MAX:  # the log names no person, so neither the namespace
        log.warning("a person has over %d private note texts: the oldest are not read", _TEXTS_MAX)
    rows = sorted([*rows, *committed], key=lambda r: int(r["version"]))
    private: list[tuple[str, Any]] = []
    moved: list[Any] = []
    for r in {(r["memory_key"], r["content_sha256"]): r for r in rows}.values():
        value = read_memory_value(r["value"])
        if r["expire_reason"] == MOVED_TO_TEAM:
            moved.append(value)
        else:
            private.append((str(r["memory_key"]), value))
    return private, moved
