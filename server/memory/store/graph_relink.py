"""The reads and inserts of the relink pass (`memory.app.graph_relink`): the row links
stored without their row's sort key, the key links of a namespace that no row link
covers, the rows that link a fact at a value they no longer hold, and the rows retired
behind another. Every statement is scoped to one org and namespace, but the list of the
namespaces that hold links, and none of them deletes or updates.

A page is the next rows of one table in its own order, cut with `LIMIT` alone, so
ClickHouse reads that key range in order and each part stops once it has read the page's
size. A `LIMIT BY` between the order and the limit keeps every part reading to the end
of the namespace, which makes a sweep's reads grow with the square of its size. The rows
a page repeats are a key's stored copies, which a merge collapses only inside one
partition (a key link written again in a later month keeps a copy in each month), or a
row's several links. They are read next to each other and dropped as read (`_distinct`),
so a page can hold fewer keys than the rows it read, and whether more follow is decided
by the rows read. A page of row ids (`link_page`) reads as many row links as a key leg's
slice and keeps at most a page of ids. A later statement takes the page's keys bound as
parameters, each cut to what one form field carries (`ch_params`), and does not read
them again."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, NamedTuple

from server.core import ch_params
from server.core.ch import decision_settings
from server.memory.domain import graph_relink as plan
from server.memory.domain import triples_follow_rows as tfr
from server.memory.domain.graph_relink import Candidate
from server.memory.domain.temporal_sql import EDGE_HOLDER_SQL, GRAPH_HOLDER_SQL
from server.memory.store.sql import ROW_KEY, heads_sql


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


_LINK_TABLES = (TRIPLES.keyed, PAIRS.keyed, TRIPLES.rowed, PAIRS.rowed)


async def namespaces_from(
    ch: Any, *, org: str, namespace: str, limit: int
) -> list[tuple[str, str]]:
    """The first `limit` (org, namespace) pairs holding a key link or a row link, in
    order, from (`org`, `namespace`) on. An erasure removes key links by key name and
    can leave a namespace with row links alone. Each table is read from the bound, which
    the primary key takes only spelled as `org > x OR (...)`, not as a tuple. The read
    keeps `LIMIT 1 BY`, since a namespace holds many links and a plain `LIMIT` would
    name one, so every listing reads each table from the bound to its end."""
    tables = "\n            UNION DISTINCT\n            ".join(
        f"""(SELECT org, namespace FROM {table}
            WHERE org > {{org:String}} OR (org = {{org:String}} AND namespace >= {{ns:String}})
            ORDER BY org, namespace
            LIMIT 1 BY org, namespace
            LIMIT {{limit:UInt32}})"""
        for table in _LINK_TABLES
    )
    rows = await ch.query_all(
        f"""
        SELECT org, namespace FROM (
            {tables}
        )
        ORDER BY org, namespace
        LIMIT {{limit:UInt32}}
        """,
        params={"org": org, "ns": namespace, "limit": limit},
    )
    return [(str(r["org"]), str(r["namespace"])) for r in rows]


async def holds_links(ch: Any, *, org: str, namespace: str) -> bool:
    """Whether the namespace holds a key link or a row link: the tables
    `namespaces_from` reads, each by its sort key's (org, namespace) prefix. A decision
    statement: its answer becomes the namespace's link format, which never changes."""
    reads = " UNION ALL ".join(
        f"""(SELECT 1 FROM {table}
            WHERE org = {{org:String}} AND namespace = {{ns:String}} LIMIT 1)"""
        for tables in (TRIPLES, PAIRS)
        for table in (tables.keyed, tables.rowed)
    )
    rows = await ch.query_all(
        f"SELECT 1 FROM ({reads}) LIMIT 1 SETTINGS select_sequential_consistency = 1",
        params={"org": org, "ns": namespace},
        settings=decision_settings(),
    )
    return bool(rows)


def _distinct[T](rows: list[T]) -> list[T]:
    """`rows`, read in their table's order, without the second and later copies of one
    key, which that order reads next to each other."""
    return [row for i, row in enumerate(rows) if not i or row != rows[i - 1]]


def past_sql(columns: Sequence[str]) -> str:
    """`columns` past `{after_0}`, `{after_1}`, ... in the tables' order, spelled as
    `a > x OR (a = x AND (...))` so the read starts at that place in the sort key."""
    cond = ""
    for i, col in reversed(list(enumerate(columns))):
        param = f"{{after_{i}:String}}"
        cond = f"{col} > {param} OR ({col} = {param} AND ({cond}))" if cond else f"{col} > {param}"
    return cond


# What the legs read of a head.
_HEAD = "memory_id, memory_key, agent, user_id, session_id, content_sha256"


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


def _unlinked_sql(tables: LinkTables, keys: str, heads_where: str) -> str:
    """Of the key links the SELECT `keys` reads (fact, memory key), the first `more` (key
    link, row of that key) pairs in the order (fact, memory key, row) for which no link of
    the row names the fact at any value."""
    fact = ", ".join(tables.fact)
    facts = ", ".join(f"k.{col}" for col in tables.fact)
    heads = heads_sql(_HEAD, "memory_key IN (SELECT memory_key FROM keys)", heads_where)
    facet = ""
    if tables is TRIPLES:
        among = f"SELECT {fact} FROM keys"
        facet = f"AND ({facts}) NOT IN ({_FACET_ONLY_SQL.format(among=among)})"
    return f"""
        WITH keys AS ({keys}
        ),
        heads AS ({heads}
        )
        SELECT toString(h.memory_id) AS id, toString(h.agent) AS agent,
               h.user_id AS user_id, h.session_id AS session_id,
               toString(h.content_sha256) AS sha, k.memory_key AS memory_key,
               {", ".join(f"k.{col} AS {col}" for col in tables.fact)}
        FROM keys AS k
        INNER JOIN heads AS h ON h.memory_key = k.memory_key
        -- The row links of the page's facts, read by fact. The test comes before the
        -- limit, so a page with nothing to link is one statement however many rows
        -- share its keys.
        WHERE (h.memory_id, {facts}) NOT IN (
            SELECT memory_id, {fact} FROM {tables.rowed}
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND ({fact}) IN (SELECT {fact} FROM keys)
        ) {facet}
        ORDER BY {facts}, k.memory_key, h.memory_id
        LIMIT {{more:UInt32}}
        SETTINGS select_sequential_consistency = 1
        """


def _candidate(tables: LinkTables, row: dict[str, Any]) -> Candidate:
    return Candidate(
        str(row["id"]),
        tfr.SortKey.of(row),
        str(row["sha"]),
        tuple(str(row[col]) for col in tables.fact),
    )


async def unlinked_page(
    ch: Any,
    tables: LinkTables,
    *,
    org: str,
    namespace: str,
    after: Sequence[str],
    limit: int,
    since: datetime | None,
) -> Page:
    """The next page of the namespace's key links, in the key-link table's order, with
    the facts a row of their key links at no value: at most `limit` key links and
    `limit` such (key link, row) pairs, cut between two key links
    (`plan.whole_key_links`). `after` is where the page before stopped: a key link and
    the last row read of it, empty for a key link read whole; empty for the first
    page. With `since`, only the key links seen from then on. Two reads: the key links,
    then the rows of their keys that lack a link, with the key links bound."""
    columns = (*tables.fact, "memory_key")
    key = ", ".join(columns)
    params: dict[str, Any] = {"org": org, "ns": namespace, "limit": limit}
    where = heads_where = ""
    placed = len(after) == len(columns) + 1
    inside = placed and bool(after[-1])
    if placed:
        params.update({f"after_{i}": value for i, value in enumerate(after[:-1])})
        where = f"AND ({past_sql(columns)})"
    if inside:
        # The rest of one key link's rows.
        same = " AND ".join(f"{col} = {{after_{i}:String}}" for i, col in enumerate(columns))
        where, heads_where = f"AND {same}", "memory_id > {after_row:UUID}"
    if since is not None:
        # Any stored copy seen since: the merge keeps the newest.
        where += " AND seen_at >= {since:DateTime}"
        params["since"] = since
    links = await ch.query_all(
        f"""
        SELECT {key}
        FROM {tables.keyed}
        WHERE org = {{org:String}} AND namespace = {{ns:String}} {where}
        ORDER BY {key}
        LIMIT {{limit:UInt32}}
        SETTINGS select_sequential_consistency = 1
        """,
        params=params,
    )
    if not links:
        # A key link read part of and no longer stored: on to the next.
        return Page(inside, (*after[:-1], "") if inside else (), [])
    page = _distinct([tuple(str(link[col]) for col in columns) for link in links])
    judged: dict[str, Any] = {"org": org, "ns": namespace, "more": limit + 1}
    if inside:
        judged["after_row"] = after[-1]
    keys = ch_params.bound_rows(judged, "keys", columns, ["String"] * len(columns), page)
    rows = await ch.query_all(_unlinked_sql(tables, keys, heads_where), params=judged)
    kept, cut = plan.whole_key_links([_candidate(tables, r) for r in rows], limit)
    candidates = list(kept)
    if cut is not None:
        return Page(True, cut, candidates)
    if inside:
        return Page(True, (*after[:-1], ""), candidates)
    return Page(len(links) == limit, (*page[-1], ""), candidates)


async def unlinked_of_rows(
    ch: Any, tables: LinkTables, *, org: str, namespace: str, rows: list[str]
) -> list[Candidate]:
    """Every fact the memory keys of the rows `rows` (ids) are linked to that the row
    links at no value: the whole of what those rows lack, which a page holds only a
    part of."""
    fact = ", ".join(tables.fact)
    facts = ", ".join(f"k.{col}" for col in tables.fact)
    ids = "memory_id IN {rows:Array(UUID)}"
    found = await ch.query_all(
        f"""
        WITH heads AS ({heads_sql(_HEAD, ids, ids)}
        )
        SELECT toString(h.memory_id) AS id, toString(h.agent) AS agent,
               h.user_id AS user_id, h.session_id AS session_id,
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


async def link_page(
    ch: Any,
    tables: LinkTables,
    *,
    org: str,
    namespace: str,
    after: str,
    limit: int,
    links: int,
) -> tuple[list[str], bool]:
    """The ids of at most `limit` rows the next `links` row links of the namespace name,
    after the row `after` (an id; the first ones when it is empty), in the row-link
    table's order, and whether more follow. A row's links are read next to each other,
    so the page names each row once; the next page starts after its last row."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "links": links}
    past = ""
    if after:
        past = "AND memory_id > {after:UUID}"
        params["after"] = after
    rows = await ch.query_all(
        f"""
        SELECT toString(memory_id) AS id
        FROM {tables.rowed}
        WHERE org = {{org:String}} AND namespace = {{ns:String}} {past}
        ORDER BY memory_id
        LIMIT {{links:UInt32}}
        SETTINGS select_sequential_consistency = 1
        """,
        params=params,
    )
    ids = _distinct([str(r["id"]) for r in rows])
    return ids[:limit], len(rows) == links or len(ids) > limit


# The columns of `loom.memory`'s sort key after (org, namespace), and their type as a bound
# tuple.
_KEY_COLUMNS = ROW_KEY.split(", ")
_KEY_TYPE = "Tuple(String, String, String, String)"


async def written_keys(
    ch: Any, *, org: str, namespace: str, after: Sequence[str], limit: int, since: datetime
) -> tuple[list[tuple[str, ...]], bool]:
    """The sort keys of the next `limit` versions of the namespace written from `since`
    on, after the key `after` names (its agent, user, session and memory key; the first
    ones when it is empty), in the memory table's order, and whether more follow. The
    minmax index on `updated_at` passes over the granules that hold no such version."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "limit": limit, "since": since}
    where = ""
    if len(after) == len(_KEY_COLUMNS):
        where = f"AND ({past_sql(_KEY_COLUMNS)})"
        params.update({f"after_{i}": value for i, value in enumerate(after)})
    rows = await ch.query_all(
        f"""
        SELECT {ROW_KEY}
        FROM loom.memory
        WHERE org = {{org:String}} AND namespace = {{ns:String}} {where}
          AND updated_at >= {{since:DateTime}}
        ORDER BY {ROW_KEY}
        LIMIT {{limit:UInt32}}
        SETTINGS select_sequential_consistency = 1
        """,
        params=params,
    )
    keys = _distinct([tuple(str(r[col]) for col in _KEY_COLUMNS) for r in rows])
    return keys, len(rows) == limit


async def rows_linking_another_value(
    ch: Any, tables: LinkTables, *, org: str, namespace: str, rows: Sequence[str]
) -> list[Candidate]:
    """Of the rows `rows` (ids), those that may hold graph facts, with each fact they
    link only at a value they do not hold now, facet edges aside."""
    ids = "{rows:Array(UUID)}"
    params: dict[str, Any] = {"org": org, "ns": namespace, "rows": list(rows)}
    of_ids = f"memory_id IN {ids}"
    return await _linking_another_value(ch, tables, params, found=of_ids, kept=of_ids, ids=ids)


async def written_rows_linking_another_value(
    ch: Any,
    tables: LinkTables,
    *,
    org: str,
    namespace: str,
    keys: Sequence[Sequence[str]],
    since: datetime,
) -> list[Candidate]:
    """As `rows_linking_another_value`, of the rows of the sort keys `keys` whose head
    was written from `since` on."""
    written = "updated_at >= {since:DateTime}"
    keyed, bound = ch_params.one_of(
        f"({ROW_KEY})", [tuple(key) for key in keys], "keys", of=_KEY_TYPE
    )
    found = f"{keyed} AND {written}"
    ids = "(SELECT memory_id FROM heads)"
    params: dict[str, Any] = {"org": org, "ns": namespace, "since": since, **bound}
    # A condition on the sort key holds for every head the second step reads, so it is
    # not tested again.
    return await _linking_another_value(ch, tables, params, found=found, kept=written, ids=ids)


async def _linking_another_value(
    ch: Any, tables: LinkTables, params: dict[str, Any], *, found: str, kept: str, ids: str
) -> list[Candidate]:
    """Each fact a row links only at a value it does not hold now, facet edges aside: the
    rows are the heads `heads_sql` finds by `found` and keeps by `kept`, and their links
    those of the ids in the set `ids`."""
    fact = ", ".join(tables.fact)
    facts = ", ".join(f"l.{col}" for col in tables.fact)
    heads = heads_sql(_HEAD, found, f"{kept} AND {GRAPH_HOLDER_SQL}")
    facet = ""
    if tables is TRIPLES:
        among = f"""SELECT {fact} FROM {tables.rowed}
            WHERE org = {{org:String}} AND namespace = {{ns:String}} AND memory_id IN {ids}"""
        facet = f"AND ({facts}) NOT IN ({_FACET_ONLY_SQL.format(among=among)})"
    found_rows = await ch.query_all(
        f"""
        WITH heads AS ({heads}
        )
        -- One aggregate takes the key and the hash from one row: an id can be live
        -- under two sort keys, and a mix of them names no row.
        SELECT toString(l.memory_id) AS id,
               any((toString(h.agent), h.user_id, h.session_id, h.memory_key,
                    toString(h.content_sha256))) AS head,
               head.1 AS agent, head.2 AS user_id, head.3 AS session_id,
               head.4 AS memory_key, head.5 AS sha,
               {", ".join(f"l.{col} AS {col}" for col in tables.fact)}
        FROM {tables.rowed} AS l
        INNER JOIN heads AS h ON h.memory_id = l.memory_id
        WHERE l.org = {{org:String}} AND l.namespace = {{ns:String}}
          AND l.memory_id IN {ids} {facet}
        GROUP BY l.memory_id, {facts}
        HAVING countIf(l.content_sha256 = h.content_sha256) = 0
        SETTINGS select_sequential_consistency = 1
        """,
        params=params,
    )
    return [_candidate(tables, r) for r in found_rows]


async def retired_page(
    ch: Any,
    *,
    org: str,
    namespace: str,
    after: Sequence[str],
    limit: int,
    since: datetime | None,
) -> Retired:
    """The rows of the next `limit` versions of the namespace retired behind another row
    and not deleted, after the row `after` names (its agent, user, session and memory
    key; the first ones when it is empty), in the memory table's order. With `since`,
    only the rows retired from then on, and a row retired as of a later date until that
    date. Two reads: the sort keys of the next `limit` stored versions that read so,
    without FINAL, then the heads of those keys under FINAL, which keeps those that
    still do."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "limit": limit}
    where = written = ""
    if len(after) == len(_KEY_COLUMNS):
        where = f"AND ({past_sql(_KEY_COLUMNS)})"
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
    retired = f"""status = 'superseded' AND tombstoned_at IS NULL AND superseded_by != ''
          {written}"""
    read = await ch.query_all(
        f"""
        SELECT {ROW_KEY}
        FROM loom.memory
        WHERE org = {{org:String}} AND namespace = {{ns:String}} {where}
          AND {retired}
        ORDER BY {ROW_KEY}
        LIMIT {{limit:UInt32}}
        SETTINGS select_sequential_consistency = 1
        """,
        params=params,
    )
    if not read:
        return Retired(False, (), [])
    page = _distinct([tuple(str(k[col]) for col in _KEY_COLUMNS) for k in read])
    keyed, bound = ch_params.one_of(f"({ROW_KEY})", page, "keys", of=_KEY_TYPE)
    rows = await ch.query_all(
        f"""
        SELECT toString(memory_id) AS id, superseded_by
        FROM loom.memory FINAL
        PREWHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND {keyed}
        WHERE {retired}
        ORDER BY {ROW_KEY}
        SETTINGS select_sequential_consistency = 1
        """,
        params={**params, **bound},
    )
    pairs = [(str(r["id"]), str(r["superseded_by"])) for r in rows]
    return Retired(len(read) == limit, page[-1], pairs)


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
    ids = "memory_id IN {rows:Array(UUID)}"
    heads = heads_sql(
        "toString(memory_id) AS id, value, entities", ids, f"{ids} AND {GRAPH_HOLDER_SQL}"
    )
    found = await ch.query_all(
        f"""{heads}
        SETTINGS select_sequential_consistency = 1
        """,
        params={"org": org, "ns": namespace, "rows": rows},
    )
    return {str(r["id"]): (r["value"], [str(e) for e in r["entities"]]) for r in found}


# A link stored without its row's sort key: every copy written before links carried
# one, and one a build that names its columns without the three writes.
_NO_KEY = "(agent, session_id, memory_key) = ('', '', '')"


def link_columns(tables: LinkTables) -> tuple[str, ...]:
    """The columns of a row link, as its row builder names them
    (`projections.edge_row_link`, `projections.triple_row_link`)."""
    inferred = ("inferred",) if tables is TRIPLES else ()
    return (
        "org",
        "namespace",
        "memory_id",
        "user_id",
        "content_sha256",
        *tables.fact,
        *inferred,
        "agent",
        "session_id",
        "memory_key",
    )


class KeySlice(NamedTuple):
    """One slice of a row-link table, in the table's own order: the last row id it
    holds (empty when the table has no link past the place asked) and how many of its
    links have no key in their newest copy."""

    last: str
    unkeyed: int


async def key_slice(
    ch: Any,
    tables: LinkTables,
    *,
    org: str,
    namespace: str,
    after: str,
    limit: int = 0,
    last: str = "",
) -> KeySlice:
    """The slice of the namespace's row links after the row `after` (an id; from the
    first link when it is empty) that ends at the row of the `limit`-th stored link, or
    at the row `last` when one is given: one read of the link table. The count is of
    each link's newest copy, the one a merge keeps."""
    params: dict[str, Any] = {"org": org, "ns": namespace}
    past = ""
    if after:
        past = "AND memory_id > {after:UUID}"
        params["after"] = after
    if last:
        end = "{last:UUID}"
        params["last"] = last
    else:
        end = f"""(
            SELECT max(memory_id) FROM (
                SELECT memory_id FROM {tables.rowed}
                WHERE org = {{org:String}} AND namespace = {{ns:String}} {past}
                ORDER BY memory_id
                LIMIT {{limit:UInt32}}
            )
        )"""
        params["limit"] = limit
    rows = await ch.query_all(
        f"""
        WITH {end} AS slice_end
        SELECT count() AS links, toString(slice_end) AS last, countIf({_NO_KEY}) AS unkeyed
        FROM {tables.rowed} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}} {past}
          AND memory_id <= slice_end
        SETTINGS select_sequential_consistency = 1
        """,
        params=params,
    )
    if not rows or not int(rows[0]["links"]):
        return KeySlice("", 0)
    return KeySlice(str(rows[0]["last"]), int(rows[0]["unkeyed"]))


def _key_links_sql(tables: LinkTables, past: str) -> str:
    """Write again, with its row's sort key, each link of a slice whose newest copy has
    none. The copy replaces the stored one at the next merge.

    `owed` reads each link's newest copy: a test over every stored copy would pass over
    a link written again without a key while an older copy has one, and the merge
    would then remove the key. `heads` finds a row by id as a read by id does
    (`heads_sql`). A link whose row is gone, or is stored under another user, joins
    nothing and is left. An id two keys hold takes the key of a row that holds the
    link's value now, else of a holder, else the least key.

    A pair link of a 'high' row to a pair the row does not name gets no key: the row's
    other links are taken to be gone (`temporal_sql.edge_holder_sql`), so a keyed copy
    written after the drop that deleted it would read as held. Only an erasure deletes
    triple links, so they have no such test."""
    link = ", ".join(link_columns(tables)[2:-3])
    of_link = ", ".join(f"l.{col}" for col in link_columns(tables)[2:-3])
    holder, named = GRAPH_HOLDER_SQL, ""
    if tables is PAIRS:
        holder = EDGE_HOLDER_SQL
        named = "AND (h.sensitivity != 'high' OR hasAll(h.entities, [l.entity_a, l.entity_b]))"
    owed = "memory_id IN (SELECT memory_id FROM owed)"
    heads = heads_sql(
        "memory_id, user_id, agent, session_id, memory_key, content_sha256, sensitivity,"
        f" entities, ({holder}) AS holds",
        owed,
        owed,
    )
    return f"""
        INSERT INTO {tables.rowed}
            ({", ".join(link_columns(tables))})
        WITH owed AS (
            SELECT {link}
            FROM {tables.rowed} FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}} {past}
              AND memory_id <= {{last:UUID}}
              AND {_NO_KEY}
        ),
        heads AS ({heads}
        )
        SELECT {{org:String}}, {{ns:String}}, {of_link},
               h.agent, h.session_id, h.memory_key
        FROM owed AS l
        INNER JOIN heads AS h ON h.memory_id = l.memory_id AND h.user_id = l.user_id
        WHERE (h.agent, h.session_id, h.memory_key) != ('', '', '') {named}
        ORDER BY (h.holds AND h.content_sha256 = l.content_sha256) DESC, h.holds DESC,
                 h.agent, h.session_id, h.memory_key
        LIMIT 1 BY {of_link}
        SETTINGS select_sequential_consistency = 1
        """


async def key_links(
    ch: Any, tables: LinkTables, *, org: str, namespace: str, after: str, last: str
) -> None:
    """Key the links of the slice after the row `after` (an id; empty for a leg's first
    slice) up to the row `last` (`_key_links_sql`). A repeat lands a second copy, which
    the merge collapses."""
    params = {"org": org, "ns": namespace, "last": last}
    past = ""
    if after:
        past = "AND memory_id > {after:UUID}"
        params["after"] = after
    await ch.execute(_key_links_sql(tables, past), params=params)


async def insert_pair_links(ch: Any, links: list[dict[str, Any]]) -> None:
    """Write `links` (`entity_edge_rows` rows). Synchronous, as a write's own links; a
    repeat is the same row."""
    if links:
        await ch.insert("loom.entity_edge_rows", links)
