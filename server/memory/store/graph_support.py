"""Which co-occurrence pairs a graph read may follow: the ones a row stands behind.

A pair is supported while a row links it (`loom.entity_edge_rows`) at the value the row
holds now and that row is an edge holder (`EDGE_HOLDER_SQL`: live, not deleted, not
expired, its validity not ended). The read decides it, so a delete, an expiry, a
rejection, a supersession and an ended validity stop a row's pairs with no write to the
graph, and a restore brings them back.

Each fragment is a SELECT of `(entity_a, entity_b)` keyed by the pairs a read already
holds (`pairs`: the SQL of a SELECT of two columns, the pair in its stored order), so the
links are read by pair through the table's `by_fact` projection, once, and the rows by
the ids those links name. Both are scoped by the `{org:String}` and `{ns:String}` of the
statement they are placed in."""

from __future__ import annotations

from collections.abc import Sequence

from server.memory.domain.temporal_sql import EDGE_HOLDER_SQL

# A row that was not withdrawn: neither deleted nor rejected, and not a proposal nobody
# accepted. A pair whose interval has a recorded end is read at a past time while such a
# row named it, at any of its values.
NOT_WITHDRAWN_SQL = "tombstoned_at IS NULL AND status NOT IN ('rejected', 'proposed')"


def read_once_sql(name: str, select: str, columns: Sequence[str]) -> str:
    """The `WITH` clause that names the rows of `select` (which returns `columns`) as
    `name`, read once however often the statement reads `name`. A plain `WITH name AS
    (...)` is read again at each place that names it, and the support test names the
    pairs a read reached again in each test, for their links, and those links twice: for
    the rows to read and for the pairs those rows keep. The rows are gathered into one
    array by a scalar subquery, which ClickHouse evaluates once in a statement, and
    `name` unfolds that array."""
    fields = ", ".join(f"r.{at} AS {column}" for at, column in enumerate(columns, 1))
    return f"""
    WITH (
        SELECT groupArray(({", ".join(columns)})) FROM ({select}
        )
    ) AS {name}_rows,
    {name} AS (
        SELECT {fields} FROM (SELECT arrayJoin({name}_rows) AS r)
    )"""


# What the test reads of each link of the pairs asked for.
_LINK_COLUMNS = ("entity_a", "entity_b", "memory_id", "content_sha256")


def _links_once_sql(pairs: str) -> str:
    """The `WITH` clause that names the links of `pairs` as `links`, read once: the test
    asks them for the rows to read and again for the pairs those rows keep."""
    return read_once_sql(
        "links",
        f"""
            SELECT {", ".join(_LINK_COLUMNS)}
            FROM loom.entity_edge_rows
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND (entity_a, entity_b) IN ({pairs})""",
        _LINK_COLUMNS,
    )


def supported_pairs_sql(pairs: str) -> str:
    """The pairs of `pairs` a live row names at its current value."""
    return f"""{_links_once_sql(pairs)}
            SELECT entity_a, entity_b
            FROM links
            WHERE (memory_id, content_sha256) IN (
                  SELECT memory_id, content_sha256
                  FROM loom.memory FINAL
                  WHERE org = {{org:String}} AND namespace = {{ns:String}}
                    AND memory_id IN (SELECT memory_id FROM links)
                    AND {EDGE_HOLDER_SQL})
            GROUP BY entity_a, entity_b"""


def named_pairs_sql(pairs: str) -> str:
    """The pairs of `pairs` a row that was not withdrawn named, at any of its values."""
    return f"""{_links_once_sql(pairs)}
            SELECT entity_a, entity_b
            FROM links
            WHERE memory_id IN (
                  SELECT memory_id
                  FROM loom.memory FINAL
                  WHERE org = {{org:String}} AND namespace = {{ns:String}}
                    AND memory_id IN (SELECT memory_id FROM links)
                    AND {NOT_WITHDRAWN_SQL})
            GROUP BY entity_a, entity_b"""


def followed_sql(reached: str, *, past: bool) -> str:
    """The test a read applies to each pair of `reached` (a relation with `src` and
    `dst`, and for a `past` read `open_rows` and `ended_rows`: the pair's observations
    in the read's interval with no recorded end, and with one), before it ranks them.

    Now: the pair is supported. At a past time: an observation with no recorded end
    counts while the pair is supported now, and one with a recorded end while a row that
    named the pair was not withdrawn. Support is judged now, the interval at the read's
    time."""
    pair = "(least(src, dst), greatest(src, dst))"
    asked = f"SELECT least(src, dst), greatest(src, dst) FROM {reached}"
    if not past:
        return f"{pair} IN ({supported_pairs_sql(asked)})"
    return f"""(
            (open_rows > 0 AND {pair} IN ({supported_pairs_sql(asked + " WHERE open_rows > 0")}))
            OR (ended_rows > 0
                AND {pair} IN ({named_pairs_sql(asked + " WHERE ended_rows > 0")})))"""
