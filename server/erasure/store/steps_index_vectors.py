"""The erasure steps of the index tables, the document graph tables
(`loom.chunk_vectors` and `loom.chunk_vectors_2` to `_4`, one of which holds each
namespace's index), `loom.memory_vectors`, `loom.memory_chunk_vectors` and the vector
classes' shared graph tables `loom.<class>_hnsw`, and of the staging tables a build fills
before it moves their parts in (`*_staging`): whole partitions, never rows.

Each table has one partition per (org, namespace, embedding_model), the memory index's
tables one per scope as well, and a class's tables one per base table and scope as well.
An erasure drops a staging table's partitions before the graph tables': a `REPLACE
PARTITION` the build sends between the two moves rows the second drop then removes, and
one sent after both moves nothing. It drops a namespace's partitions in every graph table
of its index, whichever one the index was placed in. ClickHouse does not search the graph
of a part that holds a deleted row, so no row leaves these tables one by one: an erasure
drops every partition of each namespace in scope. The rows are derived from
`loom.chunks`, `loom.memory_embeddings`, `loom.memory_chunks` and the classes' base
tables, which keep every row the erasure did not reach.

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
from typing import Any, Final

from server.core.ch import decision_settings
from server.core.ch_errors import UNFINISHED_CODE, error_code
from server.core.repo_base import _CHClient, _default_client
from server.core.vectors.index.classes import CLASS_INDEXES, index_graphs
from server.core.vectors.index.staging import checked_ids
from server.erasure.store import mutations
from server.erasure.store.mutations import ns_list_predicate
from server.erasure.store.predicates import ORG_NS, ORG_UID, SESSION_TURN_COPIES

CHUNK_TABLE = "loom.chunk_vectors"
MEMORY_TABLE = "loom.memory_vectors"
CHUNK_STAGING = "loom.chunk_vectors_staging"
MEMORY_STAGING = "loom.memory_vectors_staging"
MEMORY_CHUNK_TABLE = "loom.memory_chunk_vectors"
MEMORY_CHUNK_STAGING = "loom.memory_chunk_vectors_staging"
# The staging table of each index, named by its first graph table.
STAGING_OF = {
    CHUNK_TABLE: CHUNK_STAGING,
    MEMORY_TABLE: MEMORY_STAGING,
    MEMORY_CHUNK_TABLE: MEMORY_CHUNK_STAGING,
    **{spec.index_table: spec.staging_table for spec in CLASS_INDEXES.values()},
}
# The graph tables of each index, named by its first graph table.
GRAPH_TABLES_OF = {table: index_graphs(table) for table in STAGING_OF}
# The tables that hold vector copies of a document's chunks, one read each group, in the
# order the reads of what they store take them: a build's swap copies its staging rows
# into a graph table and then drops its own, so rows a swap moves between the two reads
# are where the second finds them. One read takes every graph table: a namespace's rows
# are in one of them.
CHUNK_COPIES = ((CHUNK_STAGING,), GRAPH_TABLES_OF[CHUNK_TABLE])


# Every namespace of the org that holds a row of the user in a document graph table.
USER_NAMESPACES = (
    "SELECT DISTINCT namespace FROM ("
    + " UNION ALL ".join(
        f"SELECT namespace FROM {t} WHERE {ORG_UID}" for t in GRAPH_TABLES_OF[CHUNK_TABLE]
    )
    + ") ORDER BY namespace"
)
STAGING_USER_NAMESPACES = (
    f"SELECT DISTINCT namespace FROM loom.chunk_vectors_staging WHERE {ORG_UID} ORDER BY namespace"
)
# A summary or a shared copy built from the user's memories is a search document of
# another identity in the namespace of those memories, so the namespaces of the user's
# memory rows are dropped too.
_USER_MEMORIES = (
    "WHERE org = {org:String} AND (user_id = {uid:String} OR namespace IN "
    f"(SELECT namespace FROM loom.memory WHERE {ORG_UID}))"
)
_OF_USER_MEMORIES = f"{_USER_MEMORIES} ORDER BY namespace"
MEMORY_USER_NAMESPACES = f"SELECT DISTINCT namespace FROM loom.memory_vectors {_OF_USER_MEMORIES}"
MEMORY_STAGING_USER_NAMESPACES = (
    f"SELECT DISTINCT namespace FROM loom.memory_vectors_staging {_OF_USER_MEMORIES}"
)
# The user's memory chunks are theirs, and the chunks of no user under the user's
# memories and of a summary of them (`steps_memory.delete_memory_chunks_by_user`): the
# namespaces of the user's memory rows are dropped too.
MEMORY_CHUNK_USER_NAMESPACES = (
    f"SELECT DISTINCT namespace FROM loom.memory_chunk_vectors {_OF_USER_MEMORIES}"
)
MEMORY_CHUNK_STAGING_USER_NAMESPACES = (
    f"SELECT DISTINCT namespace FROM loom.memory_chunk_vectors_staging {_OF_USER_MEMORIES}"
)
# The coded copies of memory's `ivf` scopes hold the same rows as the memory and chunk
# indexes, so the same namespaces: both copies' in one read.
MEMORY_COPY_USER_NAMESPACES = (
    f"SELECT namespace FROM (SELECT DISTINCT namespace FROM loom.memory_ivf {_USER_MEMORIES} "
    f"UNION DISTINCT SELECT DISTINCT namespace FROM loom.memory_chunk_ivf {_USER_MEMORIES}) "
    "ORDER BY namespace"
)
# The classes whose rows carry a user. An index row of a turn names the user its turn
# named when it was copied: a turn written unowned and saved by the user later names
# the user in `loom.conversation_embeddings` alone, so the namespaces of the user's turns
# there are dropped too, read before `conversations.tombstone` deletes them
# (`class_vectors.mark_conversations`). A session's digest carries the user's own id. An
# entity row of another user can name a memory key of the user, so the namespaces of the
# user's memory rows are dropped too.
_OF_USER_TURNS = (
    "WHERE org = {org:String} AND (user_id = {uid:String} OR namespace IN "
    f"(SELECT namespace FROM loom.conversation_embeddings WHERE {ORG_UID})) ORDER BY namespace"
)
CONVERSATIONS_USER_NAMESPACES = (
    f"SELECT DISTINCT namespace FROM loom.conversations_hnsw {_OF_USER_TURNS}"
)
CONVERSATIONS_STAGING_USER_NAMESPACES = (
    f"SELECT DISTINCT namespace FROM loom.conversations_hnsw_staging {_OF_USER_TURNS}"
)
ENTITIES_USER_NAMESPACES = f"SELECT DISTINCT namespace FROM loom.entities_hnsw {_OF_USER_MEMORIES}"
ENTITIES_STAGING_USER_NAMESPACES = (
    f"SELECT DISTINCT namespace FROM loom.entities_hnsw_staging {_OF_USER_MEMORIES}"
)
# A row of one session's turns in the conversation graph, and in its staging table.
SESSION_TURNS = (
    "SELECT 1 FROM loom.conversations_hnsw "
    f"WHERE org = {{org:String}} AND {SESSION_TURN_COPIES} LIMIT 1"
)
STAGING_SESSION_TURNS = (
    "SELECT 1 FROM loom.conversations_hnsw_staging "
    f"WHERE org = {{org:String}} AND {SESSION_TURN_COPIES} LIMIT 1"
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
MEMORY_CHUNK_DROP_PARTITION = (
    "ALTER TABLE loom.memory_chunk_vectors DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
MEMORY_CHUNK_STAGING_DROP_PARTITION = (
    "ALTER TABLE loom.memory_chunk_vectors_staging DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
CODE_DROP_PARTITION = (
    "ALTER TABLE loom.code_hnsw DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
CODE_STAGING_DROP_PARTITION = (
    "ALTER TABLE loom.code_hnsw_staging DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
CONVERSATIONS_DROP_PARTITION = (
    "ALTER TABLE loom.conversations_hnsw DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
CONVERSATIONS_STAGING_DROP_PARTITION = (
    "ALTER TABLE loom.conversations_hnsw_staging DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
ENTITIES_DROP_PARTITION = (
    "ALTER TABLE loom.entities_hnsw DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
ENTITIES_STAGING_DROP_PARTITION = (
    "ALTER TABLE loom.entities_hnsw_staging DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
TRACKER_DROP_PARTITION = (
    "ALTER TABLE loom.tracker_hnsw DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
TRACKER_STAGING_DROP_PARTITION = (
    "ALTER TABLE loom.tracker_hnsw_staging DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
OTHER_DROP_PARTITION = (
    "ALTER TABLE loom.other_hnsw DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
OTHER_STAGING_DROP_PARTITION = (
    "ALTER TABLE loom.other_hnsw_staging DROP PARTITION ID {partition_id:String} "
    "SETTINGS max_partition_size_to_drop = 0"
)
# Each table's drop, keyed by the table its statement names
# (tests/unit/test_erasure_chunk_vectors.py holds one for every graph table), and the read
# of the namespaces that hold a row of a user of each index's graph tables, named by the
# first, and of each staging table, where its rows carry one.
_DROPS = {
    CHUNK_TABLE: DROP_PARTITION,
    "loom.chunk_vectors_2": DROP_PARTITION_2,
    "loom.chunk_vectors_3": DROP_PARTITION_3,
    "loom.chunk_vectors_4": DROP_PARTITION_4,
    MEMORY_TABLE: MEMORY_DROP_PARTITION,
    CHUNK_STAGING: STAGING_DROP_PARTITION,
    MEMORY_STAGING: MEMORY_STAGING_DROP_PARTITION,
    MEMORY_CHUNK_TABLE: MEMORY_CHUNK_DROP_PARTITION,
    MEMORY_CHUNK_STAGING: MEMORY_CHUNK_STAGING_DROP_PARTITION,
    "loom.code_hnsw": CODE_DROP_PARTITION,
    "loom.code_hnsw_staging": CODE_STAGING_DROP_PARTITION,
    "loom.conversations_hnsw": CONVERSATIONS_DROP_PARTITION,
    "loom.conversations_hnsw_staging": CONVERSATIONS_STAGING_DROP_PARTITION,
    "loom.entities_hnsw": ENTITIES_DROP_PARTITION,
    "loom.entities_hnsw_staging": ENTITIES_STAGING_DROP_PARTITION,
    "loom.tracker_hnsw": TRACKER_DROP_PARTITION,
    "loom.tracker_hnsw_staging": TRACKER_STAGING_DROP_PARTITION,
    "loom.other_hnsw": OTHER_DROP_PARTITION,
    "loom.other_hnsw_staging": OTHER_STAGING_DROP_PARTITION,
}
_USER_NAMESPACES = {
    CHUNK_TABLE: USER_NAMESPACES,
    MEMORY_TABLE: MEMORY_USER_NAMESPACES,
    CHUNK_STAGING: STAGING_USER_NAMESPACES,
    MEMORY_STAGING: MEMORY_STAGING_USER_NAMESPACES,
    MEMORY_CHUNK_TABLE: MEMORY_CHUNK_USER_NAMESPACES,
    MEMORY_CHUNK_STAGING: MEMORY_CHUNK_STAGING_USER_NAMESPACES,
    "loom.conversations_hnsw": CONVERSATIONS_USER_NAMESPACES,
    "loom.conversations_hnsw_staging": CONVERSATIONS_STAGING_USER_NAMESPACES,
    "loom.entities_hnsw": ENTITIES_USER_NAMESPACES,
    "loom.entities_hnsw_staging": ENTITIES_STAGING_USER_NAMESPACES,
}
_PARTITIONS = (
    "SELECT _partition_id AS partition_id, count() AS n FROM {table} "
    "WHERE {where} GROUP BY _partition_id ORDER BY _partition_id"
)
# The same listing of every replica of the cluster bound as `c`, in one statement: a
# partition any of them holds, with the rows the one that holds the most counts. Each
# replica answers inside `view()`, one that holds none with no row, and one that does not
# answer fails the statement.
_PARTITIONS_ON_REPLICAS = (
    "SELECT partition_id, max(held) AS n FROM clusterAllReplicas({{c:String}}, view("
    "SELECT _partition_id AS partition_id, count() AS held FROM {table} WHERE {where} "
    "GROUP BY _partition_id)) GROUP BY partition_id ORDER BY partition_id "
    "SETTINGS skip_unavailable_shards = 0"
)
# An erasure's drop answers once every replica has dropped the partition, not the one it
# reached alone (`alter_sync` 1, ClickHouse's default), so no replica serves the rows once
# the step is recorded and the census counts. The index build's drops go without it: they
# remove copies the build no longer needs, and an inactive replica would fail each one.
EVERY_REPLICA: Final = ", alter_sync = 2"
# How long ClickHouse waits for an inactive replica before such a drop answers UNFINISHED
# (`replication_wait_for_inactive_replica_timeout`, its default).
_INACTIVE_WAIT_S: Final = 120  # not a setting: ClickHouse's default


async def _drop_on_every_replica(ch: _CHClient, drop: str, partition_id: str) -> None:
    """Send an erasure's `drop` of `partition_id`, which answers once every replica has
    dropped it (`EVERY_REPLICA`). Inside `mutations.cut_at` ClickHouse's wait for an
    inactive replica ends at the cut, and past the cut no drop starts (`WaitCut`).
    UNFINISHED, a replica that did not drop it within that wait (an inactive one, as after
    it lost its Keeper session), raises `ReplicaUnreachable`, which gives the attempt
    back: the active replicas dropped it, and a run again drops it again while the
    listing of every replica finds it."""
    left = mutations.cut_left()
    if left < 1:
        raise mutations.WaitCut("a partition drop reached the end of its worker pass")
    params = {"partition_id": partition_id}
    try:
        if left >= _INACTIVE_WAIT_S:
            await ch.execute(drop, params=params)
        else:
            wait = {"replication_wait_for_inactive_replica_timeout": int(left)}
            await ch.execute(drop, params=params, settings=wait)
    except Exception as e:
        if error_code(e) != UNFINISHED_CODE:
            raise
        raise mutations.ReplicaUnreachable(
            "an inactive ClickHouse replica did not drop the partition"
        ) from e


async def _drop_partitions(
    table: str,
    where: str,
    params: dict[str, Any],
    ch: _CHClient | None,
    keep: Collection[str] = (),
    *,
    every_replica: bool = True,
) -> int:
    """Drop every partition of `table` that holds a row under `where`, but those whose
    id `keep` names; the rows they held. The listing decides what is dropped, so a
    decision read. With no row in scope it issues no `ALTER`, so a step that runs again
    costs one read. `every_replica`: the listing reads every replica (`replica_cluster`),
    so a run again after a drop that did not end drops again a partition another replica
    still holds, and each drop answers once every replica has dropped it
    (`EVERY_REPLICA`, `_drop_on_every_replica`); a replica that does not answer the
    listing fails the step (`mutations.ReplicaUnreachable`)."""
    drop = _DROPS[table] + (EVERY_REPLICA if every_replica else "")
    ch = ch or _default_client()
    cluster = await mutations.replica_cluster(ch) if every_replica else ""
    listing = _PARTITIONS_ON_REPLICAS if cluster else _PARTITIONS
    rows = await mutations.replica_rows(
        ch,
        cluster,
        listing.format(table=table, where=where),
        {**params, "c": cluster} if cluster else params,
        settings=decision_settings(),
    )
    partitions = [
        (str(row["partition_id"]), int(row["n"]))
        for row in rows
        if str(row["partition_id"]) not in keep
    ]
    # Refused before any drop: an id of another shape is not one this step read.
    checked_ids(table, (partition_id for partition_id, _ in partitions))
    for partition_id, _ in partitions:
        if every_replica:
            await _drop_on_every_replica(ch, drop, partition_id)
        else:
            await ch.execute(drop, params={"partition_id": partition_id})
    return sum(n for _, n in partitions)


async def drop_partitions_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    table: str = CHUNK_TABLE,
    keep: Collection[str] = (),
    scope: str = "",
    every_replica: bool = True,
    ch: _CHClient | None = None,
) -> int:
    """Every partition of `table`, one graph table or staging table, of the namespace, or
    of each namespace of a list, but those whose id `keep` names; with `scope`, those of
    that scope of the one namespace alone, in a table partitioned by scope (`MEMORY_TABLE`
    and its staging table). `every_replica`: as `_drop_partitions`, False for the index
    build alone."""
    if scope:
        if not isinstance(namespace, str):
            raise ValueError("a scope's partitions are those of one namespace")
        where = f"{ORG_NS} AND scope = {{scope:String}}"
        params: dict[str, Any] = {"org": org, "ns": namespace, "scope": scope}
    elif isinstance(namespace, str):
        where, params = ORG_NS, {"org": org, "ns": namespace}
    else:
        where = ns_list_predicate(ORG_NS)
        params = {"org": org, "ns": [str(ns) for ns in namespace]}
    return await _drop_partitions(table, where, params, ch, keep, every_replica=every_replica)


async def drop_graph_partitions(
    org: str,
    namespace: str | Sequence[str],
    *,
    table: str = CHUNK_TABLE,
    every_replica: bool = True,
    ch: _CHClient | None = None,
) -> int:
    """Every partition of the namespace, or of each namespace of a list, in each graph
    table of the index whose first graph table is `table`. `every_replica`: as
    `_drop_partitions`."""
    dropped = 0
    for graph in GRAPH_TABLES_OF[table]:
        dropped += await drop_partitions_by_namespace(
            org, namespace, table=graph, every_replica=every_replica, ch=ch
        )
    return dropped


async def drop_index_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    table: str = CHUNK_TABLE,
    every_replica: bool = True,
    ch: _CHClient | None = None,
) -> int:
    """Every partition of the namespace, or of each namespace of a list, in the staging
    table and then in each graph table of the index whose first graph table is
    `table`. `every_replica`: as `_drop_partitions`, False for the index build alone."""
    staged = await drop_partitions_by_namespace(
        org, namespace, table=STAGING_OF[table], every_replica=every_replica, ch=ch
    )
    return staged + await drop_graph_partitions(
        org, namespace, table=table, every_replica=every_replica, ch=ch
    )


async def holds_session_turns(
    org: str, namespace: str, session_id: str, *, ch: _CHClient | None = None
) -> bool:
    """Whether the namespace's conversation graph, or its staging table, holds a turn of
    the session (`predicates.SESSION_TURN_COPIES`): whether a session erasure drops the
    namespace's index, so a decision read."""
    client = ch or _default_client()
    params = {"org": org, "ns": namespace, "sid": session_id}
    for sql in (SESSION_TURNS, STAGING_SESSION_TURNS):
        if await client.query_all(sql, params=params, settings=decision_settings()):
            return True
    return False


async def memory_copy_namespaces_of_user(
    org: str, user_id: str, *, ch: _CHClient | None = None
) -> list[str]:
    """Every namespace of the org whose memory copies hold a row of the user, or that
    holds a memory row of the user (`_USER_MEMORIES`): the namespaces whose copies a
    user erasure deletes, so a decision read."""
    rows = await (ch or _default_client()).query_all(
        MEMORY_COPY_USER_NAMESPACES,
        params={"org": org, "uid": user_id},
        settings=decision_settings(),
    )
    return [str(row["namespace"]) for row in rows]


async def namespaces_of_user(
    org: str, user_id: str, *, table: str = CHUNK_TABLE, ch: _CHClient | None = None
) -> list[str]:
    """Every namespace of the org whose index in a graph table of the index whose first
    graph table is `table`, or in its staging table, holds a row of the user: the
    namespaces a user erasure drops, so a decision read. The other rows of their
    partitions leave too: they are copies of rows the source table still holds. The
    staging table is read first: a build's rows move from it into a graph table (the swap
    copies them, then the build drops its own), so a swap and a drop that land between
    the two reads leave the rows where the second read finds them."""
    client = ch or _default_client()
    found: set[str] = set()
    for of in (STAGING_OF[table], table):
        rows = await client.query_all(
            _USER_NAMESPACES[of], params={"org": org, "uid": user_id}, settings=decision_settings()
        )
        found.update(str(row["namespace"]) for row in rows)
    return sorted(found)
