"""Belief-source support count for a memory.search hit pool."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from server.core import label_scope
from server.core.ch import get_client
from server.core.naming import target_of, target_sql
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import scope_and
from server.memory.api.models_search import MemorySearchInput
from server.memory.app.search.named_memories import (
    MemoryTerm,
    fill_terms,
    link_names,
    memories_sql,
    memory_name,
    memory_terms,
    names_memory,
)


def _support_sql(terms: Sequence[MemoryTerm], in_scope: str) -> str:
    """The count of the live links of the memories the hits name (`names`), read the way
    `memory.ask`'s deep pass reads them: a memory `terms` read whose newest version the
    request's label condition admits, inside a narrowed read's predicates (`in_scope`),
    under the name the hit's row is stored in, and its links stored under that name and,
    for a derived shadow, the target (`named_memories.link_names`), by the memory's id.
    A key repeats across writers and versions and the link table has no identity or label
    column, so a link of another row of a hit's key counts for nobody. Each link counts
    once, by the latest row of its key: a tombstone there ends it. The statement is
    filled by `fill_terms`."""
    return f"""
        SELECT count() AS n
        FROM (
            SELECT namespace, memory_key, evidence_id,
                   argMax(tombstoned_at, created_at) AS tomb_latest
            FROM loom.memory_belief_sources
            WHERE org = {{org:String}} AND namespace IN {{linked:Array(String)}}
              AND (namespace, memory_key, memory_id) IN (
                SELECT link_name, memory_key, mid
                FROM ({memories_sql(terms, in_scope, named=True)}
                )
                ARRAY JOIN [name[1], {target_sql("name[1]")}] AS link_name
                WHERE name IN {{names:Array(Array(String))}}
              )
            GROUP BY namespace, memory_key, evidence_id
            HAVING tomb_latest IS NULL
        )
    """


async def _evidence_support_count(input: MemorySearchInput, hits: Sequence[Any]) -> int:
    """The live belief sources of the memories `hits` name (`_support_sql`); a computed row,
    an entity summary and an injected chunk name none. A label scope or read scope that
    cannot be read raises before any statement is sent, and a caller names the count it
    could not read."""
    named = [hit for hit in hits if names_memory(hit)]
    if not named:
        return 0
    names = sorted({memory_name(hit, input.namespace) for hit in named})
    stored = sorted({name[0] for name in names})
    params: dict[str, Any] = {
        "org": input.org,
        "linked": sorted({linked for name in stored for linked in link_names(name)}),
        "names": [list(name) for name in names],
    }
    in_scope = scope_and(request_scope(), params)
    by_key, by_id, _ = memory_terms(named, input, params)
    labels = await label_scope.scope(input.org, sorted({target_of(name) for name in stored}))
    sql = fill_terms(_support_sql([*by_key, *by_id], in_scope), labels, params)
    from server.observability.otel import traced

    with traced("ch.query.memory_belief_sources", op="evidence_support", keys=len(names)):
        rows = await get_client().query_all(sql, params=params)
    return int(rows[0]["n"]) if rows else 0
