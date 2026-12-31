"""Belief-source support count for a memory.search hit pool."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from server.core import label_scope, request_work
from server.core.ch import get_client
from server.core.naming import target_of, target_sql
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import scope_and
from server.memory.api.models_search import MemorySearchInput
from server.memory.app.search.named_memories import (
    MemoryTerm,
    copy_source_term,
    fill_terms,
    link_names,
    memories_sql,
    memory_name,
    memory_terms,
    names_memory,
)
from server.memory.domain.search_types import hit_row, is_shared_row

# The hits whose own key names no stored memory, so no link is stored under it: a
# conversation chunk (`chunk:<session>:<n>`) and a current-state observation
# (`observation:<attr>`). Both read the identity of a row, so `names_memory` holds.
_KEYED_APART = frozenset({"chunk", "observation"})


def _support_sql(named: Sequence[MemoryTerm], copied: Sequence[MemoryTerm], in_scope: str) -> str:
    """The count of the live links of the memories the hits name, read the way `memory.ask`'s
    deep pass reads them: a memory whose newest version the request's label condition
    admits, inside a narrowed read's predicates (`in_scope`, `memories_sql`). A memory a
    hit names (`named`) is the one under the name the hit's row is stored in (`names`),
    and its links are stored under that name and, for a derived shadow, the target
    (`named_memories.link_names`); the memory a shared copy was promoted from (`copied`) is
    named exactly by its entry, in the copy's namespace, while its newest version there is
    live. A key repeats across writers and versions and the link table has no identity or
    label column, so a link is followed by the memory's id, and a link of another row of a
    hit's key counts for no other hit. The link table keeps one row per key and turn, so
    each link is judged by its latest row, as a merge keeps it: the memory that row names,
    and whether that row is a tombstone, which ends the link, read over the flag since
    `argMax` skips NULLs. `created_at` is whole seconds, and a tie goes to the tombstone,
    which a merge keeps when it is written last: `stamp` orders by `created_at` and then
    the flag in one integer, since a tuple key nearly doubles the aggregation's memory on a
    key many rows link. The statement is filled by `fill_terms`."""
    served: list[str] = []
    if named:
        served.append(f"""
                    SELECT link_name, memory_key, mid
                    FROM ({memories_sql(named, in_scope, named=True)}
                    )
                    ARRAY JOIN [name[1], {target_sql("name[1]")}] AS link_name
                    WHERE name IN {{names:Array(Array(String))}}""")
    if copied:
        served.append(f"""
                    SELECT name[1] AS link_name, memory_key, mid
                    FROM ({memories_sql(copied, in_scope, named=True, live=True)}
                    )""")
    return f"""
        WITH (
            SELECT groupUniqArray((link_name, memory_key, mid))
            FROM ({" UNION ALL ".join(served)}
            )
        ) AS served
        SELECT count() AS n
        FROM (
            SELECT namespace, memory_key, evidence_id,
                   argMax(
                       memory_id, toUInt64(created_at) * 2 + (tombstoned_at IS NOT NULL) AS stamp
                   ) AS link_memory,
                   argMax(tombstoned_at IS NOT NULL, stamp) AS deleted
            FROM loom.memory_belief_sources
            WHERE org = {{org:String}} AND namespace IN {{linked:Array(String)}}
              AND (namespace, memory_key) IN (
                SELECT arrayJoin(arrayMap(link -> (link.1, link.2), served))
              )
            GROUP BY namespace, memory_key, evidence_id
            HAVING NOT deleted AND has(served, (namespace, memory_key, link_memory))
        )
    """


async def _evidence_support_count(input: MemorySearchInput, hits: Sequence[Any]) -> int:
    """The live belief sources of the memories `hits` name (`_support_sql`): a row hit its
    own memory, a record hit the memory it cites or its writer's row, and a shared copy the
    memory it was promoted from (`named_memories.copy_source_term`). A computed row, a
    digest and an entity summary read no row, and a conversation chunk and an observation
    are keyed apart from their row (`_KEYED_APART`): they name none, and a page that names
    none sends no statement. A label scope or read scope that cannot be read raises before
    any statement is sent, and a caller names the count it could not read.

    The statement prunes by the names and keys alone and judges the rows after, so the rows
    and bytes it reads grow with a row at a hit's key the caller is not served and with its
    links. Before it is sent, the request's store figures are held back by the scope it
    reads under (`request_work.withhold_store_parts_under`): always where its condition
    reads a label column, else where the org may hold a labelled row."""
    named: list[Any] = []
    copies: set[tuple[str, str]] = set()
    for hit in hits:
        if is_shared_row(hit):
            copies.add(hit_row(hit, input.namespace))
        elif names_memory(hit) and getattr(hit, "source", "") not in _KEYED_APART:
            named.append(hit)
    if not named and not copies:
        return 0
    names = sorted({memory_name(hit, input.namespace) for hit in named})
    stored = sorted({name[0] for name in names} | {ns for ns, _ in copies})
    params: dict[str, Any] = {
        "org": input.org,
        "linked": sorted({linked for name in stored for linked in link_names(name)}),
    }
    in_scope = scope_and(request_scope(), params)
    by_key, by_id, _ = memory_terms(named, input, params)
    if named:
        params["names"] = [list(name) for name in names]
    copied = [copy_source_term(sorted(copies), input, params)] if copies else []
    labels = await label_scope.scope(input.org, sorted({target_of(name) for name in stored}))
    sql = fill_terms(_support_sql([*by_key, *by_id], copied, in_scope), labels, params)
    await request_work.withhold_store_parts_under(input.org, labels)
    from server.observability.otel import traced

    with traced(
        "ch.query.memory_belief_sources",
        op="evidence_support",
        keys=len(names) + len(copies),
    ):
        rows = await get_client().query_all(sql, params=params)
    return int(rows[0]["n"]) if rows else 0
