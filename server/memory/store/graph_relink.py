"""The reads and inserts of the relink pass (`memory.app.graph_relink`): the key links
of a namespace that no row link covers, and the rows that link a triple at a value they
no longer hold. Every statement is scoped to one org and namespace, but the list of the
namespaces that hold key links, and none of them deletes or updates."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, NamedTuple

from server.memory.domain.graph_relink import Candidate
from server.memory.domain.temporal_sql import GRAPH_HOLDER_SQL


@dataclass(frozen=True)
class LinkTables:
    """One kind of fact: the table linking it to a memory key, the table linking it to a
    row and a value, and the columns that name it."""

    keyed: str
    rowed: str
    fact: tuple[str, ...]


TRIPLES = LinkTables(
    "loom.entity_triple_memories", "loom.entity_triple_rows", ("subject", "relation", "object")
)
PAIRS = LinkTables("loom.entity_edge_memories", "loom.entity_edge_rows", ("entity_a", "entity_b"))


class Page(NamedTuple):
    """One page of a leg: how many keys it read, the last of them (where the next page
    starts), and the facts found without a link."""

    size: int
    last: tuple[str, ...]
    candidates: list[Candidate]


async def namespaces_from(
    ch: Any, *, org: str, namespace: str, limit: int
) -> list[tuple[str, str]]:
    """The first `limit` (org, namespace) pairs holding a key link, in order, from
    (`org`, `namespace`) on."""
    rows = await ch.query_all(
        """
        SELECT org, namespace FROM (
            SELECT DISTINCT org, namespace FROM loom.entity_triple_memories
            WHERE (org, namespace) >= ({org:String}, {ns:String})
            UNION DISTINCT
            SELECT DISTINCT org, namespace FROM loom.entity_edge_memories
            WHERE (org, namespace) >= ({org:String}, {ns:String})
        )
        ORDER BY org, namespace
        LIMIT {limit:UInt32}
        """,
        params={"org": org, "ns": namespace, "limit": limit},
    )
    return [(str(r["org"]), str(r["namespace"])) for r in rows]


def _past(columns: Sequence[str]) -> str:
    """`columns` past `{after_0}`, `{after_1}`, ... in the tables' order, spelled as
    `a > x OR (a = x AND (...))` so the read starts at that place in the sort key."""
    cond = ""
    for i, col in reversed(list(enumerate(columns))):
        param = f"{{after_{i}:String}}"
        cond = f"{col} > {param} OR ({col} = {param} AND ({cond}))" if cond else f"{col} > {param}"
    return cond


def _unlinked_sql(tables: LinkTables, page_where: str, limit: str) -> str:
    """The key links of one page and, of them, each (key link, row of that key) no row
    link of the row names at any value. One row per fact found, and one row with an
    empty `id` when there is none: the page's size and last key come with both."""
    fact = ", ".join(tables.fact)
    key = f"{fact}, memory_key"
    return f"""
        WITH page AS (
            SELECT DISTINCT {key}
            FROM {tables.keyed}
            WHERE org = {{org:String}} AND namespace = {{ns:String}} {page_where}
            ORDER BY {key}
            {limit}
        ),
        heads AS (
            SELECT memory_id, memory_key, user_id, content_sha256
            FROM loom.memory FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND memory_key IN (SELECT memory_key FROM page)
        )
        SELECT w.size AS size, w.last AS last, c.id AS id, c.user_id AS user_id,
               c.sha AS sha, c.memory_key AS memory_key,
               {", ".join(f"c.{col} AS {col}" for col in tables.fact)}
        FROM (SELECT 1 AS one, count() AS size, max(({key})) AS last FROM page) AS w
        LEFT JOIN (
            SELECT 1 AS one, toString(h.memory_id) AS id, h.user_id AS user_id,
                   toString(h.content_sha256) AS sha, p.memory_key AS memory_key,
                   {", ".join(f"p.{col} AS {col}" for col in tables.fact)}
            FROM page AS p
            INNER JOIN heads AS h ON h.memory_key = p.memory_key
            -- The row links of the page's facts, read by fact.
            WHERE (h.memory_id, {", ".join(f"p.{col}" for col in tables.fact)}) NOT IN (
                SELECT memory_id, {fact} FROM {tables.rowed}
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND ({fact}) IN (SELECT {fact} FROM page)
            )
        ) AS c ON c.one = w.one
        SETTINGS select_sequential_consistency = 1, join_use_nulls = 0
        """


def _page(tables: LinkTables, rows: list[dict[str, Any]]) -> Page:
    if not rows or not int(rows[0]["size"]):
        return Page(0, (), [])
    candidates = [
        Candidate(
            str(r["id"]),
            str(r["user_id"]),
            str(r["sha"]),
            tuple(str(r[col]) for col in tables.fact),
            str(r.get("memory_key") or ""),
        )
        for r in rows
        if r["id"]
    ]
    return Page(int(rows[0]["size"]), tuple(str(v) for v in rows[0]["last"]), candidates)


async def unlinked_page(
    ch: Any,
    tables: LinkTables,
    *,
    org: str,
    namespace: str,
    after: Sequence[str],
    limit: int,
) -> Page:
    """The next `limit` key links of the namespace after the key `after` (the first ones
    when it is empty), in the key-link table's order, and the facts among them that a
    row of their key links at no value."""
    columns = (*tables.fact, "memory_key")
    params: dict[str, Any] = {"org": org, "ns": namespace, "limit": limit}
    where = ""
    if len(after) == len(columns):
        where = f"AND ({_past(columns)})"
        params.update({f"after_{i}": value for i, value in enumerate(after)})
    rows = await ch.query_all(_unlinked_sql(tables, where, "LIMIT {limit:UInt32}"), params=params)
    return _page(tables, rows)


async def unlinked_of_keys(
    ch: Any, tables: LinkTables, *, org: str, namespace: str, keys: list[str]
) -> list[Candidate]:
    """Every fact the memory keys `keys` are linked to that a row of the key links at no
    value: the whole of what those rows lack, which a page holds only a part of."""
    rows = await ch.query_all(
        _unlinked_sql(tables, "AND memory_key IN {keys:Array(String)}", ""),
        params={"org": org, "ns": namespace, "keys": keys},
    )
    return _page(tables, rows).candidates


async def rows_linking_another_value(
    ch: Any, *, org: str, namespace: str, after: str, limit: int
) -> Page:
    """The next `limit` rows of the namespace that link a triple, after the row `after`
    (an id; the first ones when it is empty), in the row-link table's order, and of
    them the rows that may hold graph facts with each triple they link only at a value
    they do not hold now."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "limit": limit}
    where = ""
    if after:
        where = "AND memory_id > {after:UUID}"
        params["after"] = after
    rows = await ch.query_all(
        f"""
        WITH page AS (
            SELECT DISTINCT memory_id
            FROM loom.entity_triple_rows
            WHERE org = {{org:String}} AND namespace = {{ns:String}} {where}
            ORDER BY memory_id
            LIMIT {{limit:UInt32}}
        ),
        heads AS (
            SELECT memory_id, user_id, content_sha256
            FROM loom.memory FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND memory_id IN (SELECT memory_id FROM page)
              AND {GRAPH_HOLDER_SQL}
        )
        SELECT w.size AS size, tuple(toString(w.last)) AS last, c.id AS id,
               c.user_id AS user_id, c.sha AS sha, c.subject AS subject,
               c.relation AS relation, c.object AS object
        FROM (SELECT 1 AS one, count() AS size, max(memory_id) AS last FROM page) AS w
        LEFT JOIN (
            SELECT 1 AS one, toString(l.memory_id) AS id, any(h.user_id) AS user_id,
                   toString(any(h.content_sha256)) AS sha, l.subject AS subject,
                   l.relation AS relation, l.object AS object
            FROM loom.entity_triple_rows AS l
            INNER JOIN heads AS h ON h.memory_id = l.memory_id
            WHERE l.org = {{org:String}} AND l.namespace = {{ns:String}}
              AND l.memory_id IN (SELECT memory_id FROM page)
            GROUP BY l.memory_id, l.subject, l.relation, l.object
            HAVING countIf(l.content_sha256 = h.content_sha256) = 0
        ) AS c ON c.one = w.one
        SETTINGS select_sequential_consistency = 1, join_use_nulls = 0
        """,
        params=params,
    )
    return _page(TRIPLES, rows)


async def insert_pair_links(ch: Any, links: list[dict[str, Any]]) -> None:
    """Write `links` (`entity_edge_rows` rows). Synchronous, as a write's own links; a
    repeat is the same row."""
    if links:
        await ch.insert("loom.entity_edge_rows", links)
