"""The reads and inserts of the relink pass (`memory.app.graph_relink`): the key links
of a namespace that no row link covers, the rows that link a fact at a value they no
longer hold, and the rows retired behind another. Every statement is scoped to one org
and namespace, but the list of the namespaces that hold key links, and none of them
deletes or updates."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, NamedTuple

from server.memory.domain import graph_relink as plan
from server.memory.domain import triples_follow_rows as tfr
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
    """One page of a leg: whether the leg has more to read, where the next page starts,
    and the facts found without a link."""

    more: bool
    after: tuple[str, ...]
    candidates: list[Candidate]


class Retired(NamedTuple):
    """One page of the rows retired behind another: as `Page`, with each row's id and
    the id it was retired behind."""

    more: bool
    after: tuple[str, ...]
    pairs: list[tuple[str, str]]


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


# Of the triples {among} selects, those stored only as facet edges. No row is linked
# to one: the build before this one reads such a link as a stated triple's
# (rolling-upgrade rule 116).
_FACET_ONLY_SQL = """
    SELECT subject, relation, object
    FROM loom.entity_triples
    WHERE org = {{org:String}} AND namespace = {{ns:String}}
      AND (subject, relation, object) IN ({among})
    GROUP BY subject, relation, object
    HAVING countIf(provenance != 'facet') = 0
"""


def _unlinked_sql(tables: LinkTables, keys_where: str, heads_where: str) -> str:
    """One page of key links and, of them, the first `more` (key link, row of that key)
    pairs in the order (fact, memory key, row) for which no link of the row names the
    fact at any value. One row per pair, and one row with an empty `id` when there is
    none: the page's size and last key link come with both."""
    fact = ", ".join(tables.fact)
    key = f"{fact}, memory_key"
    facts = ", ".join(f"k.{col}" for col in tables.fact)
    facet = ""
    if tables is TRIPLES:
        among = f"SELECT {fact} FROM keys"
        facet = f"AND ({facts}) NOT IN ({_FACET_ONLY_SQL.format(among=among)})"
    return f"""
        WITH keys AS (
            SELECT DISTINCT {key}
            FROM {tables.keyed}
            WHERE org = {{org:String}} AND namespace = {{ns:String}} {keys_where}
            ORDER BY {key}
            LIMIT {{limit:UInt32}}
        ),
        heads AS (
            SELECT memory_id, memory_key, user_id, content_sha256
            FROM loom.memory FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND memory_key IN (SELECT memory_key FROM keys) {heads_where}
        )
        SELECT w.size AS size, w.last AS last, c.id AS id, c.user_id AS user_id,
               c.sha AS sha, c.memory_key AS memory_key,
               {", ".join(f"c.{col} AS {col}" for col in tables.fact)}
        FROM (SELECT 1 AS one, count() AS size, max(({key})) AS last FROM keys) AS w
        LEFT JOIN (
            SELECT 1 AS one, h.memory_id AS row_id, toString(h.memory_id) AS id,
                   h.user_id AS user_id, toString(h.content_sha256) AS sha,
                   k.memory_key AS memory_key,
                   {", ".join(f"k.{col} AS {col}" for col in tables.fact)}
            FROM keys AS k
            INNER JOIN heads AS h ON h.memory_key = k.memory_key
            -- The row links of the page's facts, read by fact. The test comes before
            -- the limit, so a page with nothing to link is one statement however many
            -- rows share its keys.
            WHERE (h.memory_id, {facts}) NOT IN (
                SELECT memory_id, {fact} FROM {tables.rowed}
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND ({fact}) IN (SELECT {fact} FROM keys)
            ) {facet}
            ORDER BY {facts}, k.memory_key, h.memory_id
            LIMIT {{more:UInt32}}
        ) AS c ON c.one = w.one
        ORDER BY {", ".join(f"c.{col}" for col in tables.fact)}, c.memory_key, c.row_id
        SETTINGS select_sequential_consistency = 1, join_use_nulls = 0
        """


def _candidate(tables: LinkTables, row: dict[str, Any]) -> Candidate:
    return Candidate(
        str(row["id"]),
        str(row["user_id"]),
        str(row["sha"]),
        tuple(str(row[col]) for col in tables.fact),
        str(row.get("memory_key") or ""),
    )


async def unlinked_page(
    ch: Any,
    tables: LinkTables,
    *,
    org: str,
    namespace: str,
    after: Sequence[str],
    limit: int,
) -> Page:
    """The next page of the namespace's key links, in the key-link table's order, with
    the facts a row of their key links at no value: at most `limit` key links and
    `limit` such (key link, row) pairs, cut between two key links
    (`plan.whole_key_links`). `after` is where the page before stopped: a key link and
    the last row read of it, empty for a key link read whole; empty for the first
    page."""
    columns = (*tables.fact, "memory_key")
    params: dict[str, Any] = {"org": org, "ns": namespace, "limit": limit, "more": limit + 1}
    keys_where = heads_where = ""
    placed = len(after) == len(columns) + 1
    inside = placed and bool(after[-1])
    if placed:
        params.update({f"after_{i}": value for i, value in enumerate(after[:-1])})
        keys_where = f"AND ({_past(columns)})"
    if inside:
        # The rest of one key link's rows.
        same = " AND ".join(f"{col} = {{after_{i}:String}}" for i, col in enumerate(columns))
        keys_where, heads_where = f"AND {same}", "AND memory_id > {after_row:UUID}"
        params["after_row"] = after[-1]
    rows = await ch.query_all(_unlinked_sql(tables, keys_where, heads_where), params=params)
    size = int(rows[0]["size"]) if rows else 0
    if not size:
        # A key link read part of and no longer stored: on to the next.
        return Page(inside, (*after[:-1], "") if inside else (), [])
    read = [_candidate(tables, r) for r in rows if r["id"]]
    kept, cut = plan.whole_key_links(read, limit)
    candidates = list(kept)
    if cut is not None:
        return Page(True, cut, candidates)
    if inside:
        return Page(True, (*after[:-1], ""), candidates)
    return Page(size == limit, (*(str(v) for v in rows[0]["last"]), ""), candidates)


async def unlinked_of_rows(
    ch: Any, tables: LinkTables, *, org: str, namespace: str, rows: list[str]
) -> list[Candidate]:
    """Every fact the memory keys of the rows `rows` (ids) are linked to that the row
    links at no value: the whole of what those rows lack, which a page holds only a
    part of."""
    fact = ", ".join(tables.fact)
    facts = ", ".join(f"k.{col}" for col in tables.fact)
    found = await ch.query_all(
        f"""
        WITH heads AS (
            SELECT memory_id, memory_key, user_id, content_sha256
            FROM loom.memory FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND memory_id IN {{rows:Array(UUID)}}
        )
        SELECT toString(h.memory_id) AS id, h.user_id AS user_id,
               toString(h.content_sha256) AS sha, k.memory_key AS memory_key,
               {", ".join(f"k.{col} AS {col}" for col in tables.fact)}
        FROM (
            SELECT DISTINCT {fact}, memory_key
            FROM {tables.keyed}
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND memory_key IN (SELECT memory_key FROM heads)
        ) AS k
        INNER JOIN heads AS h ON h.memory_key = k.memory_key
        WHERE (h.memory_id, {facts}) NOT IN (
            SELECT memory_id, {fact} FROM {tables.rowed}
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND memory_id IN {{rows:Array(UUID)}}
        )
        SETTINGS select_sequential_consistency = 1
        """,
        params={"org": org, "ns": namespace, "rows": rows},
    )
    return [_candidate(tables, r) for r in found]


async def rows_linking_another_value(
    ch: Any,
    tables: LinkTables,
    *,
    org: str,
    namespace: str,
    after: str,
    limit: int,
    since: datetime | None,
) -> Page:
    """The next `limit` rows of the namespace that link a fact, after the row `after`
    (an id; the first ones when it is empty), in the row-link table's order, and of
    them the rows that may hold graph facts with each fact they link only at a value
    they do not hold now, facet edges aside. With `since`, only the rows whose head
    was written from then on."""
    fact = ", ".join(tables.fact)
    facts = ", ".join(f"l.{col}" for col in tables.fact)
    params: dict[str, Any] = {"org": org, "ns": namespace, "limit": limit}
    where = written = facet = ""
    if after:
        where = "AND memory_id > {after:UUID}"
        params["after"] = after
    if since is not None:
        written = "AND updated_at >= {since:DateTime}"
        params["since"] = since
    if tables is TRIPLES:
        among = f"""SELECT {fact} FROM {tables.rowed}
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND memory_id IN (SELECT memory_id FROM page)"""
        facet = f"AND ({facts}) NOT IN ({_FACET_ONLY_SQL.format(among=among)})"
    rows = await ch.query_all(
        f"""
        WITH page AS (
            SELECT DISTINCT memory_id
            FROM {tables.rowed}
            WHERE org = {{org:String}} AND namespace = {{ns:String}} {where}
            ORDER BY memory_id
            LIMIT {{limit:UInt32}}
        ),
        heads AS (
            SELECT memory_id, user_id, content_sha256
            FROM loom.memory FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND memory_id IN (SELECT memory_id FROM page)
              AND {GRAPH_HOLDER_SQL} {written}
        )
        SELECT w.size AS size, toString(w.last) AS last, c.id AS id,
               c.user_id AS user_id, c.sha AS sha,
               {", ".join(f"c.{col} AS {col}" for col in tables.fact)}
        FROM (SELECT 1 AS one, count() AS size, max(memory_id) AS last FROM page) AS w
        LEFT JOIN (
            SELECT 1 AS one, toString(l.memory_id) AS id, any(h.user_id) AS user_id,
                   toString(any(h.content_sha256)) AS sha,
                   {", ".join(f"l.{col} AS {col}" for col in tables.fact)}
            FROM {tables.rowed} AS l
            INNER JOIN heads AS h ON h.memory_id = l.memory_id
            WHERE l.org = {{org:String}} AND l.namespace = {{ns:String}}
              AND l.memory_id IN (SELECT memory_id FROM page) {facet}
            GROUP BY l.memory_id, {facts}
            HAVING countIf(l.content_sha256 = h.content_sha256) = 0
        ) AS c ON c.one = w.one
        SETTINGS select_sequential_consistency = 1, join_use_nulls = 0
        """,
        params=params,
    )
    size = int(rows[0]["size"]) if rows else 0
    if not size:
        return Page(False, (), [])
    return Page(
        size == limit, (str(rows[0]["last"]),), [_candidate(tables, r) for r in rows if r["id"]]
    )


async def retired_page(
    ch: Any,
    *,
    org: str,
    namespace: str,
    after: Sequence[str],
    limit: int,
    since: datetime | None,
) -> Retired:
    """The next `limit` rows of the namespace retired behind another row and not
    deleted, after the row `after` names (its agent, user, session and memory key; the
    first ones when it is empty), in the memory table's order. With `since`, only the
    rows retired from then on, and a row retired as of a later date until that date."""
    columns = ("agent", "user_id", "session_id", "memory_key")
    params: dict[str, Any] = {"org": org, "ns": namespace, "limit": limit}
    where = written = ""
    if len(after) == len(columns):
        where = f"AND ({_past(columns)})"
        params.update({f"after_{i}": value for i, value in enumerate(after)})
    if since is not None:
        # A retirement carries `updated_at` forward. A duplicate's stamps `invalid_at`,
        # and only that dates one a verdict wrote one above the version it read. A
        # value update's `invalid_at` is the date of the row it was retired behind, so
        # its version dates it: the wall-clock nanoseconds it was written at
        # (`next_version`).
        written = """AND (updated_at >= {since:DateTime} OR invalid_at >= {since:DateTime}
               OR version >= toUnixTimestamp64Nano(toDateTime64({since:DateTime}, 9)))"""
        params["since"] = since
    rows = await ch.query_all(
        f"""
        SELECT agent, user_id, session_id, memory_key, toString(memory_id) AS id,
               superseded_by
        FROM loom.memory FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}} {where}
          AND status = 'superseded' AND tombstoned_at IS NULL AND superseded_by != ''
          {written}
        ORDER BY agent, user_id, session_id, memory_key
        LIMIT {{limit:UInt32}}
        SETTINGS select_sequential_consistency = 1
        """,
        params=params,
    )
    if not rows:
        return Retired(False, (), [])
    last = tuple(str(rows[-1][col]) for col in columns)
    pairs = [(str(r["id"]), str(r["superseded_by"])) for r in rows]
    return Retired(len(rows) == limit, last, pairs)


async def triple_links_of(
    ch: Any, *, org: str, namespace: str, rows: list[str]
) -> set[tuple[str, str, tfr.Triple]]:
    """The triple links of the rows `rows` (ids): (memory_id, content_sha256, triple)."""
    if not rows:
        return set()
    found = await ch.query_all(
        """
        SELECT DISTINCT toString(memory_id) AS id, toString(content_sha256) AS sha,
               subject, relation, object
        FROM loom.entity_triple_rows
        WHERE org = {org:String} AND namespace = {ns:String}
          AND memory_id IN {rows:Array(UUID)}
        SETTINGS select_sequential_consistency = 1
        """,
        params={"org": org, "ns": namespace, "rows": rows},
    )
    return {
        (str(r["id"]), str(r["sha"]), (str(r["subject"]), str(r["relation"]), str(r["object"])))
        for r in found
    }


async def values_of(
    ch: Any, *, org: str, namespace: str, rows: list[str]
) -> dict[str, tuple[Any, list[str]]]:
    """The stored value and entities of each of the rows `rows` (ids) that may hold
    graph facts, by id."""
    found = await ch.query_all(
        f"""
        SELECT toString(memory_id) AS id, value, entities
        FROM loom.memory FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND memory_id IN {{rows:Array(UUID)}}
          AND {GRAPH_HOLDER_SQL}
        SETTINGS select_sequential_consistency = 1
        """,
        params={"org": org, "ns": namespace, "rows": rows},
    )
    return {str(r["id"]): (r["value"], [str(e) for e in r["entities"]]) for r in found}


async def insert_pair_links(ch: Any, links: list[dict[str, Any]]) -> None:
    """Write `links` (`entity_edge_rows` rows). Synchronous, as a write's own links; a
    repeat is the same row."""
    if links:
        await ch.insert("loom.entity_edge_rows", links)
