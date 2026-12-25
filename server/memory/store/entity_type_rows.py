"""`loom.entity_type_rows`: the accepted type an extraction gave an entity in one memory
row. The entity projection builds the rows (`projections.write_entity_types`)."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any

from server.core import label_scope
from server.core.ch_params import chunks, one_of
from server.core.ch_writes import async_insert_settings
from server.memory.domain.temporal_sql import TYPE_HOLDER_SQL

# Rows one statement of the type read may scan (a page whose names pass one 64 KiB
# parameter is read in several, each with this cap); past it the read fails, and a page
# with no type filter answers without types (`entity_types_unread`), a filtered one with
# the rows it labelled (`entity_types_capped`).
# ponytail: one cap for the whole page; a per-(entity, type) count kept at write time if
# pages past it need their types.
# not a setting: a type only labels the page.
MAX_ROWS_READ = 2_000_000
# Memory rows of one entity the read checks: an entity typed in more is voted on this
# many, chosen by a hash of the row id among every row that ever gave it an accepted type
# (a retired or deleted row takes a place and gives no vote), so it costs at most this many
# `loom.memory` granules in each part that holds the namespace's rows, however many rows
# type it.
VOTE_SAMPLE = 256
# Rows a read of the entities of a type set (`type_set_sql`) or of the type counts
# (`type_counts_sql`) may scan: two namespaces of 2M type rows. Each reads a namespace's
# whole key range, as `entity_type` follows `entity` in the sort key; past the cap the
# read fails, and the filter or the count is not served.
# not a setting: a bound on one statement's scan, as MAX_ROWS_READ is
TYPE_SET_ROWS_MAX = 4_000_000


async def insert_rows(ch: Any, rows: Sequence[dict[str, Any]]) -> None:
    """Insert type rows; a replay's repeat collapses in the ReplacingMergeTree."""
    await ch.insert("loom.entity_type_rows", list(rows), settings=async_insert_settings())


async def entity_types(
    ch: Any,
    *,
    org: str,
    namespace: str,
    entities: Collection[str],
    accepted: Collection[str],
    clusters: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, str]:
    """The type of each of `entities` that has one: of `accepted`, the entity types the
    namespace's ontology snapshot accepts, the one the most distinct rows gave it, the
    first by name on a tie;
    with `clusters`, the one the rows of every stored name `clusters[entity]` holds gave
    it (the entity's cluster in the namespace's identity; none for an empty one). Of
    an entity typed in more than `VOTE_SAMPLE` rows, the one most of `VOTE_SAMPLE` of them
    gave it, chosen by `cityHash64(memory_id)` among every row that ever gave it an
    accepted type. A row counts while it holds the value that gave the type
    (`TYPE_HOLDER_SQL`): a delete, a revision, a retirement, an expiry or a 'high' relabel
    stops its vote, and a restore of that value brings it back; the end of the row's
    validity window does not. A revised row is one row, all its versions' type rows one
    place, and it votes once: for the first by name of the types its value was given. The
    type rows are read by key range from 128-row granules, and each voting row by its
    identity, `loom.memory`'s sort key: three reads of each entity's key range and one
    `loom.memory` granule per voting row in each part that holds the namespace's rows.
    A type no longer accepted takes no place in an entity's sample, and as `entity_type`
    follows `entity` in the sort key, the granules that hold only its rows are skipped and
    count toward no cap. A row the request's label condition leaves out gives no vote.
    Raises past `MAX_ROWS_READ`."""
    if not entities or not accepted:
        return {}
    groups = {e: (e,) for e in entities} | dict(clusters or {})
    votes: dict[str, dict[str, int]] = {}
    # Bound in as many parameters as the accepted types need, rendered once for both reads.
    accepted_in, bound = one_of("entity_type", sorted(accepted), "acc")
    params: dict[str, Any] = {"org": org, "ns": namespace, **bound}
    names = await label_scope.where(params, org=org, targets=[namespace])
    for part in chunks(sorted({n for e in entities for n in groups[e]})):
        rows = await ch.query_all(
            f"""
            WITH voting AS (
                SELECT DISTINCT org, namespace, entity, memory_id, agent, user_id, session_id,
                       memory_key
                FROM loom.entity_type_rows
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND entity IN {{entities:Array(String)}}
                  AND {accepted_in}
                ORDER BY entity, cityHash64(memory_id)
                LIMIT {VOTE_SAMPLE} BY entity)
            SELECT entity, first_type AS entity_type, count() AS rows
            FROM (
                SELECT entity, memory_id, min(entity_type) AS first_type
                FROM loom.entity_type_rows
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND entity IN {{entities:Array(String)}}
                  AND {accepted_in}
                  AND (entity, memory_id) IN (SELECT entity, memory_id FROM voting)
                  AND (memory_id, content_sha256) IN (
                    SELECT memory_id, content_sha256 FROM loom.memory FINAL
                    WHERE (org, namespace, agent, user_id, session_id, memory_key) IN (
                          SELECT org, namespace, agent, user_id, session_id, memory_key
                          FROM voting)
                      AND {names} AND {TYPE_HOLDER_SQL})
                GROUP BY entity, memory_id)
            GROUP BY entity, first_type
            """,
            params={**params, "entities": part},
            # Skip indexes off: a primary-key read, which the n-gram index on `memory_key`
            # only slows.
            settings={
                "max_rows_to_read": MAX_ROWS_READ,
                "read_overflow_mode": "throw",
                "use_skip_indexes": 0,
            },
        )
        for r in rows:
            votes.setdefault(str(r["entity"]), {})[str(r["entity_type"])] = int(r["rows"])
    out: dict[str, str] = {}
    for entity in entities:
        summed: dict[str, int] = {}
        for name in groups[entity]:
            for entity_type, n in votes.get(name, {}).items():
                summed[entity_type] = summed.get(entity_type, 0) + n
        if summed:
            out[entity] = min(summed, key=lambda t: (-summed[t], t))
    return out


def type_set_sql(
    org: str, sets: Mapping[str, Collection[str]], *, most: int
) -> tuple[str, dict[str, Any]]:
    """(the statement, its parameters) that reads the entities a type row of each
    namespace of `sets` gives one of its types, at most `most` a namespace: rows
    `(namespace, entity)`. Each namespace's set is bound on its own, in as many parameters
    as it needs, so no form field passes its bound however many subtypes a type has. No
    holder check: what a filtered read serves is checked against the vote."""
    params: dict[str, Any] = {"org": org, "nss": sorted(sets)}
    typed = []
    for i, (namespace, names) in enumerate(sorted(sets.items())):
        held, bound = one_of("entity_type", sorted(names), f"t{i}")
        params |= {f"ns{i}": namespace, **bound}
        typed.append(f"(namespace = {{ns{i}:String}} AND {held})")
    sql = f"""
        SELECT namespace, entity
        FROM loom.entity_type_rows
        WHERE org = {{org:String}} AND namespace IN {{nss:Array(String)}}
          AND ({" OR ".join(typed)})
        GROUP BY namespace, entity
        LIMIT {int(most)} BY namespace
        SETTINGS max_rows_to_read = {TYPE_SET_ROWS_MAX}, read_overflow_mode = 'throw'
    """
    return sql, params


def type_counts_sql(
    org: str, namespace: str, accepted: Collection[str]
) -> tuple[str, dict[str, Any]]:
    """(the statement, its parameters) that counts the entities of each of `accepted`, the
    namespace's accepted entity types: rows `(entity_type, n)`. An entity counts once,
    under the type the most memory rows gave it (the first by name on a tie). No holder
    check and no label condition, so a count may hold an entity whose typing row was
    deleted since: the counts are approximate."""
    held, bound = one_of("entity_type", sorted(accepted), "acc")
    sql = f"""
        SELECT top_type AS entity_type, count() AS n
        FROM (
            SELECT entity, argMin(entity_type, (-toInt64(typed_rows), entity_type)) AS top_type
            FROM (
                SELECT entity, entity_type, uniqExact(memory_id) AS typed_rows
                FROM loom.entity_type_rows
                WHERE org = {{org:String}} AND namespace = {{ns:String}} AND {held}
                GROUP BY entity, entity_type)
            GROUP BY entity)
        GROUP BY top_type
        SETTINGS max_rows_to_read = {TYPE_SET_ROWS_MAX}, read_overflow_mode = 'throw'
    """
    return sql, {"org": org, "ns": namespace, **bound}
