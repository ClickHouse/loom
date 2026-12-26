"""The erasure steps of the index tables, the document graph tables
(`loom.chunk_vectors` and `loom.chunk_vectors_2` to `_4`, one of which holds each
namespace's index) and `loom.memory_vectors`, and of the staging tables a build fills
before it moves their parts in, `loom.chunk_vectors_staging` and
`loom.memory_vectors_staging`: whole partitions, never rows.

Each table has one partition per (org, namespace, embedding_model), and the memory
tables one per scope as well. An erasure drops a staging table's partitions before the
graph tables': a `REPLACE PARTITION` the build sends between the two moves rows the
second drop then removes, and one sent after both moves nothing. It drops a namespace's
partitions in every graph table of its index, whichever one the index was placed in.
ClickHouse does not search the graph of a part that holds a deleted row, so no row
leaves these tables one by one: an erasure drops every partition of each namespace in
scope. The rows are
derived from `loom.chunks` and `loom.memory_embeddings`, which keep every row the
erasure did not reach.

A partition is addressed by its id. The id is read from `_partition_id` under the
scope's own (org, namespace) predicate, checked to be hexadecimal and bound as a
parameter: ClickHouse derives it as a hash of the partition tuple, so no org or
namespace name reaches the statement. The drop carries
`max_partition_size_to_drop = 0`: ClickHouse refuses a drop above its size limit
otherwise, and an erasure must not wait for an operator to lift it.

The saga steps that call these (`server/erasure/app/saga_steps.py`) ask for the index
to be built again before and after the drop, and wait out a fill statement that may
still commit.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import Any

from server.core.repo_base import _CHClient, _default_client
from server.core.vectors.index.staging import checked_ids
from server.erasure.store.mutations import ns_list_predicate
from server.erasure.store.predicates import ORG_NS, ORG_UID

CHUNK_TABLE = "loom.chunk_vectors"
CHUNK_TABLE_2 = "loom.chunk_vectors_2"
CHUNK_TABLE_3 = "loom.chunk_vectors_3"
CHUNK_TABLE_4 = "loom.chunk_vectors_4"
MEMORY_TABLE = "loom.memory_vectors"
CHUNK_STAGING = "loom.chunk_vectors_staging"
MEMORY_STAGING = "loom.memory_vectors_staging"
# The staging table of each index table, named by its first graph table.
STAGING_OF = {CHUNK_TABLE: CHUNK_STAGING, MEMORY_TABLE: MEMORY_STAGING}
# The graph tables of each index, named by its first graph table
# (`classes.CLASS_TABLES`; tests/unit/test_erasure_chunk_vectors.py ties the two).
GRAPH_TABLES_OF = {
    CHUNK_TABLE: (CHUNK_TABLE, CHUNK_TABLE_2, CHUNK_TABLE_3, CHUNK_TABLE_4),
    MEMORY_TABLE: (MEMORY_TABLE,),
}
# The tables that hold vector copies of a document's chunks, one read each group, in the
# order the reads of what they store take them: a build's swap copies its staging rows
# into a graph table and then drops its own, so rows a swap moves between the two reads
# are where the second finds them. One read takes every graph table: a namespace's rows
# are in one of them.
CHUNK_COPIES = ((CHUNK_STAGING,), GRAPH_TABLES_OF[CHUNK_TABLE])


# Every namespace of the org that holds a row of the user in a document graph table.
USER_NAMESPACES = (
    "SELECT DISTINCT namespace FROM ("
    f"SELECT namespace FROM loom.chunk_vectors WHERE {ORG_UID} "
    f"UNION ALL SELECT namespace FROM loom.chunk_vectors_2 WHERE {ORG_UID} "
    f"UNION ALL SELECT namespace FROM loom.chunk_vectors_3 WHERE {ORG_UID} "
    f"UNION ALL SELECT namespace FROM loom.chunk_vectors_4 WHERE {ORG_UID}"
    ") ORDER BY namespace"
)
STAGING_USER_NAMESPACES = (
    f"SELECT DISTINCT namespace FROM loom.chunk_vectors_staging WHERE {ORG_UID} ORDER BY namespace"
)
# A summary or a shared copy built from the user's memories is a search document of
# another identity in the namespace of those memories, so the namespaces of the user's
# memory rows are dropped too.
_OF_USER_MEMORIES = (
    "WHERE org = {org:String} AND (user_id = {uid:String} OR namespace IN "
    f"(SELECT namespace FROM loom.memory WHERE {ORG_UID})) ORDER BY namespace"
)
MEMORY_USER_NAMESPACES = f"SELECT DISTINCT namespace FROM loom.memory_vectors {_OF_USER_MEMORIES}"
MEMORY_STAGING_USER_NAMESPACES = (
    f"SELECT DISTINCT namespace FROM loom.memory_vectors_staging {_OF_USER_MEMORIES}"
)
# Each spelled out, so the mutation inventory test sees it.
DROP_PARTITION = (
    "ALTER TABLE loom.chunk_vectors DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
DROP_PARTITION_2 = (
    "ALTER TABLE loom.chunk_vectors_2 DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
DROP_PARTITION_3 = (
    "ALTER TABLE loom.chunk_vectors_3 DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
DROP_PARTITION_4 = (
    "ALTER TABLE loom.chunk_vectors_4 DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
MEMORY_DROP_PARTITION = (
    "ALTER TABLE loom.memory_vectors DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
STAGING_DROP_PARTITION = (
    "ALTER TABLE loom.chunk_vectors_staging DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
MEMORY_STAGING_DROP_PARTITION = (
    "ALTER TABLE loom.memory_vectors_staging DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
# The partition drop of each table.
_DROPS = {
    CHUNK_TABLE: DROP_PARTITION,
    CHUNK_TABLE_2: DROP_PARTITION_2,
    CHUNK_TABLE_3: DROP_PARTITION_3,
    CHUNK_TABLE_4: DROP_PARTITION_4,
    MEMORY_TABLE: MEMORY_DROP_PARTITION,
    CHUNK_STAGING: STAGING_DROP_PARTITION,
    MEMORY_STAGING: MEMORY_STAGING_DROP_PARTITION,
}
# The user's namespaces of an index's graph tables, named by the first, and of each
# staging table.
_USER_NAMESPACES = {
    CHUNK_TABLE: USER_NAMESPACES,
    MEMORY_TABLE: MEMORY_USER_NAMESPACES,
    CHUNK_STAGING: STAGING_USER_NAMESPACES,
    MEMORY_STAGING: MEMORY_STAGING_USER_NAMESPACES,
}
_PARTITIONS = (
    "SELECT _partition_id AS partition_id, count() AS n FROM {table} "
    "WHERE {where} GROUP BY _partition_id ORDER BY _partition_id"
)


async def _drop_partitions(
    table: str,
    where: str,
    params: dict[str, Any],
    ch: _CHClient | None,
    keep: Collection[str] = (),
) -> int:
    """Drop every partition of `table` that holds a row under `where`, but those whose
    id `keep` names; the rows they held. With no row in scope it issues no `ALTER`, so a
    step that runs again costs one read."""
    drop = _DROPS[table]
    ch = ch or _default_client()
    rows = await ch.query_all(_PARTITIONS.format(table=table, where=where), params=params)
    partitions = [
        (str(row["partition_id"]), int(row["n"]))
        for row in rows
        if str(row["partition_id"]) not in keep
    ]
    # Refused before any drop: an id of another shape is not one this step read.
    checked_ids(table, (partition_id for partition_id, _ in partitions))
    for partition_id, _ in partitions:
        await ch.execute(drop, params={"partition_id": partition_id})
    return sum(n for _, n in partitions)


async def drop_partitions_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    table: str = CHUNK_TABLE,
    keep: Collection[str] = (),
    ch: _CHClient | None = None,
) -> int:
    """Every partition of `table`, one graph table or staging table, of the namespace, or
    of each namespace of a list, but those whose id `keep` names."""
    if isinstance(namespace, str):
        return await _drop_partitions(table, ORG_NS, {"org": org, "ns": namespace}, ch, keep)
    names = {"org": org, "ns": [str(ns) for ns in namespace]}
    return await _drop_partitions(table, ns_list_predicate(ORG_NS), names, ch, keep)


async def drop_graph_partitions(
    org: str,
    namespace: str | Sequence[str],
    *,
    table: str = CHUNK_TABLE,
    ch: _CHClient | None = None,
) -> int:
    """Every partition of the namespace, or of each namespace of a list, in each graph
    table of the index whose first graph table is `table`."""
    dropped = 0
    for graph in GRAPH_TABLES_OF[table]:
        dropped += await drop_partitions_by_namespace(org, namespace, table=graph, ch=ch)
    return dropped


async def drop_index_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    table: str = CHUNK_TABLE,
    ch: _CHClient | None = None,
) -> int:
    """Every partition of the namespace, or of each namespace of a list, in the staging
    table and then in each graph table of the index whose first graph table is
    `table`."""
    staged = await drop_partitions_by_namespace(org, namespace, table=STAGING_OF[table], ch=ch)
    return staged + await drop_graph_partitions(org, namespace, table=table, ch=ch)


async def namespaces_of_user(
    org: str, user_id: str, *, table: str = CHUNK_TABLE, ch: _CHClient | None = None
) -> list[str]:
    """Every namespace of the org whose index in a graph table of the index whose first
    graph table is `table`, or in its staging table, holds a row of the user: the
    namespaces a user erasure drops. The other rows of their partitions leave too: they
    are copies of rows the source table still holds. The staging table is read first: a
    build's rows move from it into a graph table (the swap copies them, then the build
    drops its own), so a swap and a drop that land between the two reads leave the rows
    where the second read finds them."""
    client = ch or _default_client()
    found: set[str] = set()
    for of in (STAGING_OF[table], table):
        rows = await client.query_all(_USER_NAMESPACES[of], params={"org": org, "uid": user_id})
        found.update(str(row["namespace"]) for row in rows)
    return sorted(found)
