"""Which co-occurrence pairs a graph read may follow: the ones a row stands behind.

A pair is supported while a row links it (`loom.entity_edge_rows`) at the value the row
holds now and that row is an edge holder (`EDGE_HOLDER_SQL`: live, not deleted, not
expired, its validity not ended). The read decides it, so a delete, an expiry, a
rejection, a supersession and an ended validity stop a row's pairs with no write to the
graph, and a restore brings them back.

Each fragment is a SELECT of `(entity_a, entity_b)` keyed by the pairs a read already
holds (`pairs`: the SQL of a SELECT of two columns, the pair in its stored order), and
every read in it is by key: the links by pair through the table's `by_fact` projection,
and the rows those links name through their keys (`_heads_sql`), which visits every
identity of the links' users under the pairs' key names. All are scoped by the
`{org:String}` and `{ns:String}` of the statement they are placed in. A `windowed`
fragment also takes the `{days:UInt32}` and `{now_s:UInt32}` of the retention window in
force (`history.RETAINED_SQL`)."""

from __future__ import annotations

from collections.abc import Sequence

from server.memory.domain.temporal_sql import EDGE_HOLDER_SQL
from server.memory.store.history import RETAINED_SQL

# A row that was not withdrawn: neither deleted nor rejected, and not a proposal nobody
# accepted. A pair whose interval has a recorded end is read at a past time while such a
# row named it, at any of its values.
NOT_WITHDRAWN_SQL = "tombstoned_at IS NULL AND status NOT IN ('rejected', 'proposed')"


def read_once_sql(name: str, select: str, columns: Sequence[str]) -> str:
    """The `WITH` clause that names the rows of `select` (which returns `columns`) as
    `name`, read once however often the statement reads `name`. A plain `WITH name AS
    (...)` is read again at each place that names it, and the support test names the
    pairs a read reached again in each test, for their links and for their keys. The
    rows are gathered into one array by a scalar subquery, which ClickHouse evaluates
    once in a statement, and `name` unfolds that array."""
    fields = ", ".join(f"r.{at} AS {column}" for at, column in enumerate(columns, 1))
    return f"""
    WITH (
        SELECT groupArray(({", ".join(columns)})) FROM ({select}
        )
    ) AS {name}_rows,
    {name} AS (
        SELECT {fields} FROM (SELECT arrayJoin({name}_rows) AS r)
    )"""


def _heads_sql(pairs: str, columns: str, test: str, *, windowed: bool) -> str:
    """`columns` of the current row of each key that names a pair of `pairs`, where the
    row passes `test`.

    `memory_id` is no key of `loom.memory`: a read by the ids the links name goes
    through a skip index and reads the namespace. So the rows are found by key: the
    keys that name the pairs (`loom.entity_edge_memories`, by pair), the identities
    that hold those keys (`loom.memory_versions`, through its `by_key` projection),
    and the rows of those identities by the sort key, where `FINAL` folds a few
    granules. Users of one namespace share key names and a key link names no
    identity, so the identities are narrowed to the users of the pairs' links. A
    link names its row's user and no agent or session: the read visits every
    identity of those users under those key names, across agents and sessions, with
    each stored version of it. The row read does not grow with other users' holders
    of a key name. The identity read skips them only inside one agent's run of a key
    name: holders under other agents are read and dropped. A write links a pair to
    its row's key whenever it links it to the row, so these are the rows the links
    name, and the other rows of the same users under the same key names, which the
    caller's test on the link drops.
    Every writer of a link stamps it with the `user_id` of the row it names: a write
    and its replay with the identity the row is written under, and a revision, the
    write-back after a drop and the relink worker with the row's own column. So the
    narrowing loses no row.

    A link whose row is not found this way supports nothing. A user's erasure removes
    key links by key name. A row whose value is older than the versions mirror has
    no stored version until its next write. A retention window removes a key's
    versions at its first write plus the window while a later `expires_at` keeps its
    row: `windowed` drops a row past the window, whether or not a merge has removed
    its versions, so a version written after that brings no pair back. When the
    window is lengthened or removed, a row it had passed supports its pairs again
    only where no merge had removed its versions, or from the next write of its
    key."""
    retained = RETAINED_SQL if windowed else ""
    return f"""
                  SELECT {columns}
                  FROM loom.memory FINAL
                  PREWHERE org = {{org:String}} AND namespace = {{ns:String}}
                    AND (agent, user_id, session_id, memory_key) IN (
                        SELECT agent, user_id, session_id, memory_key
                        FROM loom.memory_versions
                        WHERE org = {{org:String}} AND namespace = {{ns:String}}
                          AND memory_key IN (
                              SELECT memory_key
                              FROM loom.entity_edge_memories
                              WHERE org = {{org:String}} AND namespace = {{ns:String}}
                                AND (entity_a, entity_b) IN ({pairs}))
                          AND user_id IN (
                              SELECT user_id
                              FROM loom.entity_edge_rows
                              WHERE org = {{org:String}} AND namespace = {{ns:String}}
                                AND (entity_a, entity_b) IN ({pairs})))
                  WHERE {test}{retained}"""


def supported_pairs_sql(pairs: str, *, windowed: bool) -> str:
    """The pairs of `pairs` a live row names at its current value."""
    return f"""
            SELECT entity_a, entity_b
            FROM loom.entity_edge_rows
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND (entity_a, entity_b) IN ({pairs})
              AND (memory_id, content_sha256) IN ({
        _heads_sql(pairs, "memory_id, content_sha256", EDGE_HOLDER_SQL, windowed=windowed)
    })
            GROUP BY entity_a, entity_b"""


def named_pairs_sql(pairs: str, *, windowed: bool) -> str:
    """The pairs of `pairs` a row that was not withdrawn named, at any of its values.

    A link at no value (`graph_relink.NO_VALUE`) is no value of the row: the relink
    pass writes one for a pair the row's key names and the row does not hold, so
    another row of the key name would stand behind a pair it never named."""
    return f"""
            SELECT entity_a, entity_b
            FROM loom.entity_edge_rows
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND (entity_a, entity_b) IN ({pairs})
              AND content_sha256 != ''
              AND memory_id IN ({
        _heads_sql(pairs, "memory_id", NOT_WITHDRAWN_SQL, windowed=windowed)
    })
            GROUP BY entity_a, entity_b"""


def followed_sql(reached: str, *, past: bool, windowed: bool) -> str:
    """The test a read applies to each pair of `reached` (a relation with `src` and
    `dst`, and for a `past` read `open_rows` and `ended_rows`: the pair's observations
    in the read's interval with no recorded end, and with one), before it ranks them.

    Now: the pair is supported. At a past time: an observation with no recorded end
    counts while the pair is supported now, and one with a recorded end while a row that
    named the pair was not withdrawn. Support is judged now, the interval at the read's
    time. `windowed`: a row past the retention window in force supports nothing."""
    pair = "(least(src, dst), greatest(src, dst))"
    asked = f"SELECT least(src, dst), greatest(src, dst) FROM {reached}"
    if not past:
        return f"{pair} IN ({supported_pairs_sql(asked, windowed=windowed)})"
    open_pairs = supported_pairs_sql(asked + " WHERE open_rows > 0", windowed=windowed)
    ended_pairs = named_pairs_sql(asked + " WHERE ended_rows > 0", windowed=windowed)
    return f"""(
            (open_rows > 0 AND {pair} IN ({open_pairs}))
            OR (ended_rows > 0
                AND {pair} IN ({ended_pairs})))"""
