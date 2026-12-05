"""The locate of memory.definitions.disputes: a namespace's live namespace-wide
definitions with the names each one writes, and no other part of a value."""

from __future__ import annotations

from typing import Any

from server.core.repo_base import _CHClient, _default_client
from server.identity.domain.read_scope import ReadFilters, scope_and
from server.memory.domain.definitions import DEFINITION_KEY_PREFIX
from server.memory.domain.memory_types import DEFINITION


async def definition_claims(
    org: str,
    namespace: str,
    *,
    scope: ReadFilters,
    limit: int,
    names_max: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The first `limit` active namespace-wide `definition` rows under `definition/`, by
    key: `memory_key`, `value_len`, `expires_at`, `valid_to`, `invalid_at`, `term` (the
    value's `term` when it is a string) and `aliases_raw` (the JSON text of its `aliases`,
    '' when it has none). Both read '' for a row labelled `high` and for one whose two
    texts pass `names_max` bytes together, so neither's names leave the store.

    The heads are located on key columns under FINAL and the names read by
    `(memory_id, version)` without it, so superseded versions and other identities cost
    no value read."""
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "prefix": DEFINITION_KEY_PREFIX,
        "type": DEFINITION,
        "lim": limit,
        "names_max": names_max,
    }
    return await ch.query_all(
        f"""
        WITH
            if(JSONType(value, 'term') = 'String', JSONExtractString(value, 'term'), '')
                AS written_term,
            JSONExtractRaw(value, 'aliases') AS written_aliases,
            sensitivity = 'high'
                OR length(written_term) + length(written_aliases) > {{names_max:UInt32}}
                AS withheld
        SELECT memory_key, value_len, expires_at, valid_to, invalid_at,
               if(withheld, '', written_term) AS term,
               if(withheld, '', written_aliases) AS aliases_raw
        FROM loom.memory
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND agent = '-' AND user_id = '-' AND session_id = '-'
          AND startsWith(memory_key, {{prefix:String}})
          AND (memory_id, version) IN (
              SELECT memory_id, version
              FROM loom.memory FINAL
              WHERE org = {{org:String}} AND namespace = {{ns:String}}
                AND agent = '-' AND user_id = '-' AND session_id = '-'
                AND startsWith(memory_key, {{prefix:String}})
                AND memory_type = {{type:String}} AND status = 'active'
                AND tombstoned_at IS NULL{scope_and(scope, params)}
              ORDER BY memory_key
              LIMIT {{lim:UInt32}}
          )
        ORDER BY memory_key
        LIMIT 1 BY memory_id, version
        """,
        params=params,
    )
