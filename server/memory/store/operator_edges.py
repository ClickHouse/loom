"""Reads over `loom.operator_edges` for the bundle and for upstream notes.

The table is `ReplacingMergeTree(created_at)` keyed
`(org, namespace, from_key, to_key, relation, author)`: each author of an edge holds its
own row of it, which that author's re-link or tombstone replaces, so a second author's
edge stands beside the first and a tombstone retracts its author's row alone. An edge
`(from_key, to_key, relation)` is live while any of its author rows is, and every read
here answers an edge once, as the row `collapse` picks out of its author rows. A
namespace's live edges are one keyed range read, keyset-paged on the edge, of every
author's rows or of one author's own. The
`memory.export_evidence kind=edges` handler reads through here, and `memory.backlinks`
reads a key's live links in and out, newest first, keyset-paged on each link's newest write
(`key_links`), and `memory.provenance` the live author rows of a key's links, keyset-paged
on each row's write (`touching_rows`). The writers
(`memory.link`, the digest chain, trajectory notes) insert in their own modules.

The table is partitioned by the month of `created_at`; a `FINAL` read merges an author's
rows of an edge across the partitions, so a re-link or a tombstone written in a later
month reads as that author's last write. The edge reads out of keys (`counted_edges`,
`edge_rows_out`) also read the tombstones and collapse each edge's author rows
themselves; `watched_edge_rows` answers every author's row, for a write that copies or
removes them.

The worklist walks a namespace's watched edges in windows of edge rows in key order
(`edge_window`), and it and `memory.health` ask first whether the namespace holds one
(`any_counted_edge`). Where a row may be hidden from the request, each of those reads, and
the read of the edges into one key the worklist is asked about (`edges_into` with a
scope), takes only the edges out of a key that holds a live row the request reads
(`_served_only`), and a window is one statement that also says where it ends.

A hypothesis's status is derived from every evidence edge into it (`evidence_into`), and
the hypotheses an experiment assesses are found from the edges out of it
(`edge_rows_out`): both read a slice of keys at a time and each slice page by page on the
sort key, so no status is derived from part of a key's edges and no hypothesis is missed.

A chain walk reads one hop's edges in one statement (`chain_edges`): those out of the
frontier on the sort key and those into it through the `to_key` bloom, each leg capped.
`touching_rows` reads a key's author rows in the same two legs.

An accepted link suggestion is written only when its edge is not live already
(`live_between`): writing a live watched edge again would settle its note.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Sequence
from datetime import datetime
from typing import Any, Final, Literal, NamedTuple

from server.core import label_scope
from server.core.ch_params import chunks
from server.core.datetimes import as_aware_utc
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.identity.domain.read_scope import ReadFilters
from server.memory.domain.record_kinds import EVIDENCE_RELATIONS
from server.memory.domain.upstream import WATCHED, Edge
from server.memory.store.past_time import heads_filled

EDGE_COLS = "from_key, to_key, relation, confidence, explanation, created_at"

# One row an edge out of its author rows, in edge order: the newest, a tie on the write
# second to the greater author, as `collapse` picks among live rows. The order leads with
# the sort key, so a range read streams it and stops at its LIMIT.
_EACH_EDGE_ONCE = (
    "ORDER BY from_key, to_key, relation, created_at DESC, author DESC "
    "LIMIT 1 BY from_key, to_key, relation"
)


def collapse(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row an edge `(from_key, to_key, relation)` out of its author rows: the newest
    live row while any author's row is live, else the newest tombstone. A tie on
    `created_at` keeps the greater author, so the answer does not depend on read order."""
    best: dict[tuple[str, str, str], dict[str, Any]] = {}
    for r in rows:
        edge = (str(r["from_key"]), str(r["to_key"]), str(r["relation"]))
        held = best.get(edge)
        if held is None or _rank(r) > _rank(held):
            best[edge] = r
    return list(best.values())


def _rank(r: dict[str, Any]) -> tuple[bool, datetime, str]:
    return (r["tombstoned_at"] is None, r["created_at"], str(r.get("author") or ""))


async def list_live(
    org: str,
    namespace: str,
    *,
    limit: int,
    after: tuple[str, str, str] | None = None,
    author: str | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Up to `limit` live edges of the namespace ordered by `(from_key, to_key, relation)`,
    starting strictly after that cursor, each once with its newest live row's fields. With
    an `author` ('' is the author of a write with no token), only the edges that author's
    row holds live, each with that row's fields."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ns": namespace, "lim": int(limit)}
    where = ["org = {org:String}", "namespace = {ns:String}", "tombstoned_at IS NULL"]
    if author is not None:
        where.append("author = {author:String}")
        params["author"] = author
    if after is not None:
        where.append(
            "(from_key, to_key, relation) > ({c_from:String}, {c_to:String}, {c_rel:String})"
        )
        params["c_from"], params["c_to"], params["c_rel"] = after
    return await ch.query_all(
        f"""
        SELECT {EDGE_COLS}
        FROM loom.operator_edges FINAL
        WHERE {" AND ".join(where)}
        {_EACH_EDGE_ONCE}
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )


# The column a key's links are read at, and the column of the key at their other end.
_KEY_LINK_ENDS: Final = {"in": ("to_key", "from_key"), "out": ("from_key", "to_key")}


async def key_links(
    org: str,
    namespace: str,
    key: str,
    *,
    direction: Literal["in", "out"],
    limit: int,
    after: tuple[str, str, str] | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Up to `limit` live links into `key` (`in`) or out of it (`out`): the key at the
    other end (`memory_key`) and the relation, each once at its newest live author row's
    write (`created_at`, as text), newest first, a tie by `memory_key` then `relation`,
    descending, starting strictly after that `(created_at, memory_key, relation)` cursor.
    The links into a key are found through the `to_key` bloom, those out of it on the sort
    key."""
    end, other = _KEY_LINK_ENDS[direction]
    params: dict[str, Any] = {"org": org, "ns": namespace, "key": key, "lim": int(limit)}
    having = ""
    if after is not None:
        # Past the cursor on the aggregate, so a link's newest write places it.
        having = (
            "HAVING (created_at, memory_key, relation) "
            "< ({c_at:String}, {c_key:String}, {c_rel:String})"
        )
        params["c_at"], params["c_key"], params["c_rel"] = after
    return await (ch or _default_client()).query_all(
        f"""
        SELECT {other} AS memory_key, relation, toString(max(created_at)) AS created_at
        FROM loom.operator_edges FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}} AND {end} = {{key:String}}
          AND tombstoned_at IS NULL
        GROUP BY {other}, relation
        {having}
        ORDER BY created_at DESC, memory_key DESC, relation DESC
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )


# The author rows of a key's links, newest write first: those out of the key (the sort key)
# and those into it (the `to_key` bloom), each leg in parentheses so its ORDER BY and LIMIT
# are its own, merged newest first. One `OR` of both ends prunes on neither and reads the
# namespace's whole edge range. A link from the key to itself is read by the first leg.
# `written_at` is the write time as text, which sorts as the time does.
_TOUCHING_LEG = """
    (SELECT from_key, to_key, relation, label, explanation, evidence, confidence, author,
            run_id, toString(created_at) AS written_at
     FROM loom.operator_edges FINAL
     WHERE org = {{org:String}} AND namespace = {{ns:String}} AND {end}
       AND tombstoned_at IS NULL {past}
     ORDER BY created_at DESC, from_key DESC, to_key DESC, relation DESC, author DESC
     LIMIT {{lim:UInt32}})"""


async def touching_rows(
    org: str,
    namespace: str,
    key: str,
    *,
    limit: int,
    after: tuple[str, str, str, str, str] | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Up to `limit` live author rows of the links into or out of `key`, with what each
    author wrote of the link, newest write first (`created_at`, as text), a tie by
    `from_key`, `to_key`, `relation` then `author`, descending, starting strictly after that
    `(created_at, from_key, to_key, relation, author)` cursor. What `memory.provenance`
    lists."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "key": key, "lim": int(limit)}
    past = ""
    if after is not None:
        past = (
            "AND (toString(created_at), from_key, to_key, relation, author) < ({c_at:String},"
            " {c_from:String}, {c_to:String}, {c_rel:String}, {c_by:String})"
        )
        params |= dict(zip(("c_at", "c_from", "c_to", "c_rel", "c_by"), after, strict=True))
    out_of = _TOUCHING_LEG.format(end="from_key = {key:String}", past=past)
    into = _TOUCHING_LEG.format(end="to_key = {key:String} AND from_key != {key:String}", past=past)
    return await (ch or _default_client()).query_all(
        f"""
        SELECT * FROM ({out_of}
            UNION ALL{into})
        ORDER BY written_at DESC, from_key DESC, to_key DESC, relation DESC, author DESC
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )


# The watched edges out of a key list, a primary-key range per `from_key`. Under FINAL a
# tombstone and a re-link in one second read as the last insert; `argMax` would skip a
# NULL `tombstoned_at`.
_WATCHED_EDGES_SQL = """
        SELECT from_key, to_key, relation, created_at, author, run_id, tombstoned_at, declared_at
        FROM loom.operator_edges FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND from_key IN {keys:Array(String)}
          AND relation IN {watched:Array(String)}
        """


def as_edge(r: dict[str, Any]) -> Edge:
    """An `operator_edges` row as the upstream rule reads it."""
    return Edge(
        from_key=str(r["from_key"]),
        to_key=str(r["to_key"]),
        relation=str(r["relation"]),
        written_at=as_aware_utc(r["created_at"]),
        author=str(r["author"] or ""),
        run_id=str(r["run_id"] or "-"),
        tombstoned=r["tombstoned_at"] is not None,
        declared=as_aware_utc(r["declared_at"]),
    )


async def counted_edges(
    org: str, namespace: str, from_keys: Sequence[str], *, ch: _CHClient | None = None
) -> list[Edge]:
    """The live `depends_on` and `derived_from` edges out of `from_keys`, each once
    (`collapse`); a run reflection's included (`upstream.counted` tells it apart)."""
    if not from_keys:
        return []
    params = {
        "org": org,
        "ns": namespace,
        "keys": sorted(set(from_keys)),
        "watched": sorted(WATCHED),
    }
    rows = await query_all_sliced(ch or _default_client(), _WATCHED_EDGES_SQL, params, "keys")
    return [e for e in map(as_edge, collapse(rows)) if not e.tombstoned]


async def watched_edge_rows(
    org: str,
    namespace: str,
    from_key: str,
    *,
    relations: Collection[str] = WATCHED,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Every author's row of each edge of `relations` (`depends_on` and `derived_from`
    unless named) out of `from_key`, with every stored column, tombstones included: for an
    edge write that copies or removes stored rows (a re-affirm, a re-point, a move). A
    caller that needs each edge once collapses them (`collapse`)."""
    return await author_rows_out(org, namespace, [from_key], relations=relations, ch=ch)


# Where an edge read takes the condition that its `from_key` holds a row the request reads.
_SERVED: Final = "/*served*/"

# The keys among `/*sources*/` that hold a row the request reads: a live row inside the
# read scope, under the namespace's name or its derived shadow's, that the request's label
# condition admits. Only such a row takes a note (`upstream.edge_notes`), and a labelled
# record stores its row in the shadow and its edges under the namespace's name. The heads
# are read under FINAL, so the newest version decides. The table sorts by identity before
# key, so a set of keys spread over the namespace prunes no granule, nor does the
# `memory_key_bloom` skip index under FINAL, and analysing the set costs more than the
# scan: in practice this is a scan of the namespace's rows, whatever the number of edges.
# Only a set of at most one key is handed the index, so an empty one prunes every granule.
_SERVED_KEYS = """
            SELECT memory_key FROM loom.memory FINAL
            WHERE org = {org:String} AND /*label*/ AND tombstoned_at IS NULL/*scope*/
              AND memory_key IN (/*sources*/)
            SETTINGS use_index_for_in_with_subqueries_max_values = 1"""


async def _judges(org: str, scope: ReadFilters) -> bool:
    """Whether a row at an edge's key may be hidden from the request: its read scope is
    bound below the namespace, or the org may hold a row that not every reader of its
    namespace reads (`label_scope.may_hold_labelled_rows`). Elsewhere every edge counts."""
    return scope.narrowed or await label_scope.may_hold_labelled_rows(org)


async def _served_only(
    sql: str,
    sources: str,
    scope: ReadFilters | None,
    params: dict[str, Any],
    *,
    org: str,
    namespace: str,
) -> str:
    """`sql` with its `/*served*/` mark made the served-key condition (`_served`), or
    dropped with no `scope` and where no row can be hidden from the request (`_judges`)."""
    if scope is None or not await _judges(org, scope):
        return sql.replace(_SERVED, "")
    return await _served(sql, sources, scope, params, org=org, namespace=namespace)


async def _served(
    sql: str,
    sources: str,
    scope: ReadFilters,
    params: dict[str, Any],
    *,
    org: str,
    namespace: str,
) -> str:
    """`sql` with its `/*served*/` mark made the condition that an edge's `from_key` is
    one of the keys `sources` selects that holds a row the request reads (`_SERVED_KEYS`),
    filled for the request, holding its store figures back by its scope
    (`past_time.heads_filled`). The rows are ClickHouse's copy under the Postgres
    authority: a row whose head there took a removal or moved into the shadow still counts
    until its revision is published."""
    served = f"\n          AND from_key IN ({_SERVED_KEYS.replace('/*sources*/', sources)})"
    return await heads_filled(
        sql.replace(_SERVED, served), scope, params, org=org, namespace=namespace
    )


# The live watched edges into a key list: `to_key` has a bloom index.
_EDGES_INTO = """
        FROM loom.operator_edges FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND to_key IN {keys:Array(String)}
          AND relation IN {watched:Array(String)}
          AND tombstoned_at IS NULL"""
_EDGES_INTO_SQL = f"""
        SELECT from_key, to_key, relation, created_at, author, run_id, tombstoned_at, declared_at
        {_EDGES_INTO}/*served*/
        """


async def edges_into(
    org: str,
    namespace: str,
    to_keys: Sequence[str],
    *,
    scope: ReadFilters | None = None,
    ch: _CHClient | None = None,
) -> list[Edge]:
    """The live `depends_on` and `derived_from` edges into `to_keys`, each once; a run
    reflection's included (`upstream.counted` tells it apart). With a `scope`, only those
    out of a key that holds a live row the request reads inside it (`_served_only`)."""
    if not to_keys:
        return []
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "keys": sorted(set(to_keys)),
        "watched": sorted(WATCHED),
    }
    sql = await _served_only(
        _EDGES_INTO_SQL,
        f"SELECT from_key{_EDGES_INTO}",
        scope,
        params,
        org=org,
        namespace=namespace,
    )
    rows = await query_all_sliced(ch or _default_client(), sql, params, "keys")
    return [as_edge(r) for r in collapse(rows)]


# The counted edges of a namespace whose `from_key` lies in `/*range*/`: its live watched
# edges, but a run reflection's. `relation` is LowCardinality, so the PREWHERE reads a byte
# or two a row. No FINAL: a tombstoned edge's older row a merge has not replaced yet reads
# as live, which only costs the caller its bounded count, or, as a source key, a key whose
# rows are judged in vain.
_COUNTED_EDGES = """
        FROM loom.operator_edges
        PREWHERE org = {org:String} AND namespace = {ns:String}/*range*/
          AND relation IN {watched:Array(String)}
        WHERE tombstoned_at IS NULL AND from_key != concat('reflection:', run_id)"""
_AFTER_KEY = " AND from_key > {after:String}"
_UP_TO_END = " AND from_key <= {end:String}"


def _counted_sources(range_sql: str = "") -> str:
    """The source keys of the counted edges whose `from_key` lies in `range_sql`."""
    return "SELECT from_key" + _COUNTED_EDGES.replace("/*range*/", range_sql)


# The `from_key` of the edge row `rows` past `after`, whatever its relation, read in key
# order with no FINAL: where a window of the namespace's edge rows ends.
_WINDOW_END_SQL = """
        SELECT from_key FROM loom.operator_edges
        WHERE org = {org:String} AND namespace = {ns:String} AND from_key > {after:String}
        ORDER BY from_key, to_key, relation
        LIMIT 1 OFFSET {rows:UInt32}
        """


async def window_end(
    org: str, namespace: str, *, after: str, rows: int, ch: _CHClient | None = None
) -> str | None:
    """The `from_key` of the edge row `rows` past `after`, so a window `(after, end]` holds
    at most `rows` edge rows plus that key's others; None when fewer rows are left."""
    found = await (ch or _default_client()).query_all(
        _WINDOW_END_SQL, {"org": org, "ns": namespace, "after": after, "rows": int(rows)}
    )
    return str(found[0]["from_key"]) if found else None


# The counted edges of one window of `from_key`s. A LIMIT would not bound it: FINAL over
# the month partitions reads the whole key range before it limits, so the range is.
_WINDOW_SQL = """
        SELECT from_key, to_key, relation, created_at, author, run_id, tombstoned_at, declared_at
        FROM loom.operator_edges FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND from_key > {after:String}/*end*/
          AND relation IN {watched:Array(String)}
          AND tombstoned_at IS NULL
          AND from_key != concat('reflection:', run_id)/*served*/
        """


async def counted_edge_window(
    org: str, namespace: str, *, after: str, end: str | None, ch: _CHClient | None = None
) -> list[Edge]:
    """The live counted edges whose `from_key` is past `after` and, with an `end`, at or
    before it, each once: a run reflection's left out."""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "after": after,
        "watched": sorted(WATCHED),
    }
    bound = ""
    if end is not None:
        bound, params["end"] = _UP_TO_END, end
    sql = _WINDOW_SQL.replace("/*end*/", bound).replace(_SERVED, "")
    rows = await (ch or _default_client()).query_all(sql, params)
    return [as_edge(r) for r in collapse(rows)]


# A window of the counted edges past `after` out of keys that hold a row the request
# reads: the first `{take}` edge rows in key order and the rest of the last one's key. The
# window and where it ends come from one statement, so the namespace's rows are read once
# a window for the served keys, which are judged among every counted edge past `after`
# (`_SERVED_KEYS`). FINAL reads every edge row past `after` before the LIMIT.
_SERVED_WINDOW_SQL = (
    _WINDOW_SQL.replace("/*end*/", "")
    + """ORDER BY from_key
        LIMIT {take:UInt32} WITH TIES
        """
)


class EdgeWindow(NamedTuple):
    """One window of the walk: its counted edges, each once, and the key the next window
    starts past, None where this one reaches the namespace's end."""

    edges: list[Edge]
    end: str | None


async def edge_window(
    org: str,
    namespace: str,
    *,
    after: str,
    rows: int,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> EdgeWindow:
    """The window of the namespace's counted edges past `after` in key order: at most
    `rows` edge rows plus the next one and the rest of its key, so a key's edges share a
    window. Where a row at an edge's key may be hidden from the request (`_judges`), one
    statement (`_SERVED_WINDOW_SQL`) counts and takes only the counted edge rows out of a
    key that holds a live row the request reads inside `scope` (`_served`), so a window's
    edges, where it ends and how many statements the walk sends follow no row the request
    cannot read. Elsewhere it is where the window ends among every edge row, whatever its
    relation (`window_end`), then its counted edges (`counted_edge_window`)."""
    if not await _judges(org, scope):
        end = await window_end(org, namespace, after=after, rows=rows, ch=ch)
        return EdgeWindow(
            await counted_edge_window(org, namespace, after=after, end=end, ch=ch), end
        )
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "after": after,
        "watched": sorted(WATCHED),
        "take": int(rows) + 1,
    }
    sql = await _served(
        _SERVED_WINDOW_SQL,
        _counted_sources(_AFTER_KEY),
        scope,
        params,
        org=org,
        namespace=namespace,
    )
    found = await (ch or _default_client()).query_all(sql, params)
    end = str(found[-1]["from_key"]) if len(found) > rows else None
    return EdgeWindow([as_edge(r) for r in collapse(found)], end)


# Whether the namespace holds a counted edge: where no row can be hidden from the request
# the read stops at the first one.
_ANY_COUNTED_SQL = f"""
        SELECT 1 AS found{_COUNTED_EDGES.replace("/*range*/", "")}/*served*/
        LIMIT 1
        """


async def any_counted_edge(
    org: str, namespace: str, *, scope: ReadFilters, ch: _CHClient | None = None
) -> bool:
    """Whether the namespace may hold a counted edge out of a key that holds a live row the
    request reads inside the read scope `scope` (`_served_only`): False only when it holds
    none. Where no row can be hidden from the request (`_judges`), the edges alone are
    read, and an edge out of a key no live row holds counts too."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "watched": sorted(WATCHED)}
    sql = await _served_only(
        _ANY_COUNTED_SQL, _counted_sources(), scope, params, org=org, namespace=namespace
    )
    return bool(await (ch or _default_client()).query_all(sql, params))


EDGE_PAGE: Final = 1000  # not a setting: edge rows a page
EDGE_KEYS: Final = 100  # not a setting: keys a slice, and the most keys one recompute takes

# A page's start: past the cursor `(af, at, ar, aa)` on the sort key, an author row
# itself, so a page that ends inside an edge's author rows goes on with the rest of them.
# The first term lets the primary key skip what lies before the cursor.
_AFTER = (
    "AND from_key >= {af:String} "
    "AND (from_key, to_key, relation, author) > ({af:String}, {at:String}, {ar:String}, "
    "{aa:String})"
)

# A page of the live evidence edges into a key slice (`to_key` has a bloom index).
_EVIDENCE_INTO_SQL = f"""
        SELECT from_key, to_key, relation, created_at, declared_at, author, run_id,
               tombstoned_at
        FROM loom.operator_edges FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND to_key IN {{keys:Array(String)}}
          AND relation IN {{relations:Array(String)}}
          AND tombstoned_at IS NULL {_AFTER}
        ORDER BY from_key, to_key, relation, author
        LIMIT {{page:UInt32}}
        """


# A page of every stored column of the edges of `relations` out of a key slice, tombstones
# included, with every column `ops.edge_row` writes, so a copy of a stored edge spreads its
# row.
_EDGE_ROWS_OUT_SQL = f"""
        SELECT from_key, to_key, relation, label, explanation, evidence, confidence, weight,
               author, run_id, created_at, tombstoned_at, declared_at
        FROM loom.operator_edges FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND from_key IN {{keys:Array(String)}}
          AND relation IN {{relations:Array(String)}} {_AFTER}
        ORDER BY from_key, to_key, relation, author
        LIMIT {{page:UInt32}}
        """


async def _paged(
    ch: _CHClient, sql: str, params: dict[str, Any], keys: Sequence[str]
) -> list[dict[str, Any]]:
    """Every row `sql` reads for `keys`: at most EDGE_KEYS keys a slice, cut further to fit
    one parameter, and each slice a page of EDGE_PAGE rows at a time from the cursor at the
    last page's last author row, until a page comes back short."""
    rows: list[dict[str, Any]] = []
    for start in range(0, len(keys), EDGE_KEYS):
        for part in chunks(keys[start : start + EDGE_KEYS]):
            cursor = {"af": "", "at": "", "ar": "", "aa": ""}
            while True:
                page = await ch.query_all(sql, params | cursor | {"keys": part, "page": EDGE_PAGE})
                rows += page
                if len(page) < EDGE_PAGE:
                    break
                last = page[-1]
                cursor = {
                    "af": str(last["from_key"]),
                    "at": str(last["to_key"]),
                    "ar": str(last["relation"]),
                    "aa": str(last["author"]),
                }
    return rows


async def evidence_into(
    org: str, namespace: str, to_keys: Sequence[str], *, ch: _CHClient | None = None
) -> list[Edge]:
    """Every live evidence edge (`supports`, `validates`, `refutes`, `tests`) into
    `to_keys`, each once, with when it was declared."""
    keys = sorted({k for k in to_keys if k})
    if not keys:
        return []
    params = {"org": org, "ns": namespace, "relations": sorted(EVIDENCE_RELATIONS)}
    rows = await _paged(ch or _default_client(), _EVIDENCE_INTO_SQL, params, keys)
    return [as_edge(r) for r in collapse(rows)]


async def author_rows_out(
    org: str,
    namespace: str,
    from_keys: Sequence[str],
    *,
    relations: Collection[str],
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Every author's row of each edge of `relations` out of `from_keys`, with every stored
    column, tombstones included: every page, so no row out of a key is missed."""
    keys = sorted({k for k in from_keys if k})
    if not keys:
        return []
    params = {"org": org, "ns": namespace, "relations": sorted(relations)}
    return await _paged(ch or _default_client(), _EDGE_ROWS_OUT_SQL, params, keys)


async def edge_rows_out(
    org: str,
    namespace: str,
    from_keys: Sequence[str],
    *,
    relations: Collection[str],
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Each edge of `relations` out of `from_keys` once (`collapse`), with every stored
    column, tombstones included."""
    return collapse(await author_rows_out(org, namespace, from_keys, relations=relations, ch=ch))


CHAIN_LEG_ROWS: Final = 1000  # not a setting: the edges one leg of a chain hop reads

# One hop of a chain walk: the live edges out of the frontier (the sort key) and into it
# (the `to_key` bloom), each leg in parentheses so its LIMIT is its own and counts edges,
# one row an edge. A leg leaves out the relations whose upstream lies the other way
# (`NOT IN`), so a relation in neither list, an unmapped verb included, is read on both.
# `relation` follows `to_key` in the sort key, so `NOT IN` reads the granules an `IN`
# would.
_CHAIN_EDGES_SQL = f"""
(SELECT 'from' AS leg, from_key, to_key, relation, author, created_at, declared_at
 FROM loom.operator_edges FINAL
 WHERE org = {{org:String}} AND namespace = {{ns:String}}
   AND from_key IN {{keys:Array(String)}} AND relation NOT IN {{from_skip:Array(String)}}
   AND tombstoned_at IS NULL
 {_EACH_EDGE_ONCE}
 LIMIT {{per:UInt32}})
UNION ALL
(SELECT 'to' AS leg, from_key, to_key, relation, author, created_at, declared_at
 FROM loom.operator_edges FINAL
 WHERE org = {{org:String}} AND namespace = {{ns:String}}
   AND to_key IN {{keys:Array(String)}} AND relation NOT IN {{to_skip:Array(String)}}
   AND tombstoned_at IS NULL
 {_EACH_EDGE_ONCE}
 LIMIT {{per:UInt32}})
"""


class ChainEdgeRead(NamedTuple):
    """One hop's edges, each with the leg that read it: `from` out of a frontier key, `to`
    into one; `cut` when a leg came back full, so edges past it went unread."""

    edges: list[tuple[Literal["from", "to"], Edge]]
    cut: bool


async def chain_edges(
    org: str,
    namespace: str,
    keys: Sequence[str],
    from_skip: Collection[str],
    to_skip: Collection[str],
    *,
    ch: _CHClient | None = None,
) -> ChainEdgeRead:
    """The live edges out of `keys` but those of a `from_skip` relation, and into `keys`
    but those of a `to_skip` relation, each once and each leg at most CHAIN_LEG_ROWS edges
    a slice of keys. An empty list is a caller's mistake (ValueError): `NOT IN []` would
    read every relation."""
    if not from_skip or not to_skip:
        raise ValueError("chain_edges needs non-empty relation lists")
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "from_skip": sorted(from_skip),
        "to_skip": sorted(to_skip),
        "per": CHAIN_LEG_ROWS,
    }
    edges: list[tuple[Literal["from", "to"], Edge]] = []
    cut = False
    for part in chunks(sorted(set(keys))):
        read: list[tuple[Literal["from", "to"], Edge]] = [
            ("from" if r["leg"] == "from" else "to", _chain_edge(r))
            for r in await ch.query_all(_CHAIN_EDGES_SQL, params | {"keys": part})
        ]
        cut = cut or CHAIN_LEG_ROWS in Counter(leg for leg, _ in read).values()
        edges += read
    return ChainEdgeRead(edges, cut)


def _chain_edge(r: dict[str, Any]) -> Edge:
    return Edge(
        from_key=str(r["from_key"]),
        to_key=str(r["to_key"]),
        relation=str(r["relation"]),
        written_at=as_aware_utc(r["created_at"]),
        author=str(r["author"] or ""),
        declared=as_aware_utc(r["declared_at"]),
    )


# The live edges among exact triples: the key lists bound the range read, and the tuple
# test keeps only the triples asked, each once whatever its live author rows, so no limit
# cuts a live one.
_LIVE_BETWEEN_SQL = """
        SELECT DISTINCT from_key, to_key, relation FROM loom.operator_edges FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND from_key IN {froms:Array(String)} AND to_key IN {tos:Array(String)}
          AND (from_key, to_key, relation) IN {triples:Array(Tuple(String, String, String))}
          AND tombstoned_at IS NULL
        LIMIT {n:UInt32}
        """


async def live_between(
    org: str,
    namespace: str,
    triples: Sequence[tuple[str, str, str]],
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The live edges among the `(from_key, to_key, relation)` triples asked, each once as
    its three keys; no statement for none."""
    wanted = sorted(set(triples))
    if not wanted:
        return []
    params = {
        "org": org,
        "ns": namespace,
        "froms": sorted({f for f, _, _ in wanted}),
        "tos": sorted({t for _, t, _ in wanted}),
        "triples": wanted,
        "n": len(wanted),
    }
    return await (ch or _default_client()).query_all(_LIVE_BETWEEN_SQL, params)


# The live author rows of one edge but `author`'s: a point read on the key prefix.
_OTHER_AUTHORS_SQL = """
        SELECT count() AS n FROM loom.operator_edges FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND from_key = {f:String} AND to_key = {t:String} AND relation = {r:String}
          AND author != {a:String} AND tombstoned_at IS NULL
        """


async def other_authors(
    org: str,
    namespace: str,
    from_key: str,
    to_key: str,
    relation: str,
    author: str,
    *,
    ch: _CHClient | None = None,
) -> int:
    """How many authors other than `author` hold the edge live: after a tombstone of
    `author`'s row, whether the edge is still served."""
    params = {"org": org, "ns": namespace, "f": from_key, "t": to_key, "r": relation, "a": author}
    found = await (ch or _default_client()).query_all(_OTHER_AUTHORS_SQL, params)
    return int(found[0]["n"]) if found else 0
