"""Which co-occurrence pairs a graph read may follow: the ones a row stands behind.

A pair is supported while a row links it (`loom.entity_edge_rows`) at the value the row
holds now and that row is an edge holder (`EDGE_HOLDER_SQL`: live, not deleted, not
expired, its validity not ended). The read decides it, so a delete, an expiry, a
rejection, a supersession and an ended validity stop a row's pairs with no write to the
graph, and a restore brings them back.

The test is two reads beside the pairs a read reached (`reached`, a relation with `src`
and `dst`), each gathered once in a statement (`support_sql`):

- `links`: the links of those pairs, by pair through the table's `by_fact` projection.
  Each link carries the sort key of the row it names.
- `backed`: the pairs a row that was not withdrawn names, and whether a holder names
  each at its current value (`held`). The rows are read from `loom.memory` by the sort
  keys the links carry, where `memory.get` reads them.

A link with no key names no row and supports nothing: the relink worker keys the links
written without one (`store.graph_relink.key_links`). All reads are scoped by the
`{org:String}` and `{ns:String}` of the statement they are placed in."""

from __future__ import annotations

from collections.abc import Sequence

from server.memory.domain.temporal_sql import EDGE_HOLDER_SQL

# A row that was not withdrawn: neither deleted nor rejected, and not a proposal nobody
# accepted. A pair whose interval has a recorded end is read at a past time while such a
# row named it, at any of its values.
NOT_WITHDRAWN_SQL = "tombstoned_at IS NULL AND status NOT IN ('rejected', 'proposed')"

_PAIR = "(least(src, dst), greatest(src, dst))"

_LINK_COLUMNS = (
    "entity_a",
    "entity_b",
    "agent",
    "user_id",
    "session_id",
    "memory_key",
    "memory_id",
    "content_sha256",
)

# The links of the pairs the read reached. Not under FINAL, which reads no projection,
# so every stored copy of a link is returned: a link supports while any copy carries its
# row's key. A link at no value (`graph_relink.NO_VALUE`) is no value of the row: the
# relink pass writes one for a pair the row's key names and the row does not hold.
_LINKS_SQL = f"""
        SELECT {", ".join(_LINK_COLUMNS)}
        FROM loom.entity_edge_rows
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND (entity_a, entity_b) IN (SELECT least(src, dst), greatest(src, dst) FROM reached)
          AND content_sha256 != ''"""

# The rows the links name, by their whole sort key: the key columns are tested before
# the merge, so each part is cut to the keys' granules, and the id, the hash and the
# row's state after it. The id is compared too: a key can hold two ids in turn.
_BACKED_SQL = f"""
        SELECT l.entity_a AS entity_a, l.entity_b AS entity_b,
               max(h.holds AND h.content_sha256 = l.content_sha256) AS held
        FROM links AS l
        INNER JOIN (
            SELECT agent, user_id, session_id, memory_key, memory_id, content_sha256,
                   ({EDGE_HOLDER_SQL}) AS holds
            FROM loom.memory FINAL
            PREWHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND (agent, user_id, session_id, memory_key) IN (
                  SELECT agent, user_id, session_id, memory_key FROM links)
            WHERE {NOT_WITHDRAWN_SQL}
        ) AS h USING (agent, user_id, session_id, memory_key, memory_id)
        GROUP BY entity_a, entity_b"""


def read_once_sql(*relations: tuple[str, str, Sequence[str]]) -> str:
    """The `WITH` clause that names the rows of each (name, select, columns) as `name`,
    read once however often the statement reads `name`. A plain `WITH name AS (...)` is
    read again at each place that names it, and the support test names the pairs a read
    reached, their links and the pairs backed more than once. The rows of each are
    gathered into one array by a scalar subquery, which ClickHouse evaluates once in a
    statement, and `name` unfolds that array. A select may read the names before it."""
    parts = []
    for name, select, columns in relations:
        fields = ", ".join(f"r.{at} AS {column}" for at, column in enumerate(columns, 1))
        parts.append(f"""(
        SELECT groupArray(({", ".join(columns)})) FROM ({select}
        )
    ) AS {name}_rows,
    {name} AS (
        SELECT {fields} FROM (SELECT arrayJoin({name}_rows) AS r)
    )""")
    return "\n    WITH " + ",\n    ".join(parts)


def support_sql(reached: str, columns: Sequence[str]) -> str:
    """The `WITH` clause of a read that tests support: `reached` (the rows of the
    SELECT `reached`, which returns `columns`, `src` and `dst` among them), the `links`
    of its pairs and the pairs `backed`, each read once."""
    return read_once_sql(
        ("reached", reached, columns),
        ("links", _LINKS_SQL, _LINK_COLUMNS),
        ("backed", _BACKED_SQL, ("entity_a", "entity_b", "held")),
    )


def followed_sql(*, past: bool) -> str:
    """The test a read applies to each pair of `reached` under `support_sql` (for a
    `past` read `reached` also has `open_rows` and `ended_rows`: the pair's
    observations in the read's interval with no recorded end, and with one), before it
    ranks them.

    Now: a holder names the pair at its current value. At a past time: an observation
    with no recorded end counts while that is so now, and one with a recorded end while
    a row that named the pair was not withdrawn. Support is judged now, the interval at
    the read's time. A holder is a row that was not withdrawn, so one `backed` serves
    both tests."""
    held = f"{_PAIR} IN (SELECT entity_a, entity_b FROM backed WHERE held)"
    if not past:
        return held
    return f"""(
            (open_rows > 0 AND {held})
            OR (ended_rows > 0 AND {_PAIR} IN (SELECT entity_a, entity_b FROM backed)))"""
