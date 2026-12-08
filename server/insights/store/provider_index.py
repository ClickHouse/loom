"""The `derive_index` action: the index table follows an embedding change.

`loom.chunk_vectors` holds copies of `loom.chunks` vectors under a vector index of
one width, so it gets no rebuild twin. At publication its rows, which are the old
model's, are removed, and its index is declared for the new width
(`server/core/schema/vector_index_ddl.py`): ClickHouse refuses every insert of
another width.

Each statement is decided by what the table holds and declares, so a publication
that runs again after a lost response changes nothing a second time, and a table
that is empty and already declared for the new width gets no statement at all.
"""

from server.core.repo_base import _CHClient, _default_client
from server.core.schema import vector_index_ddl

# TRUNCATE is refused above the server's table-size limit unless the statement lifts
# it; a publication runs under a drained fence and must not wait for an operator.
TRUNCATE = "TRUNCATE TABLE loom.chunk_vectors SYNC SETTINGS max_table_size_to_drop = 0"
_ROWS = "SELECT count() AS rows FROM loom.chunk_vectors"
_DECLARED = (
    "SELECT type_full FROM system.data_skipping_indices "
    "WHERE database = currentDatabase() AND table = {table:String} AND name = {name:String}"
)


async def reset_derived_index(dimensions: int, *, ch: _CHClient | None = None) -> None:
    """Empty the index table and declare its index for `dimensions`-wide vectors.

    The caller holds the rebuild's exclusive fence with every writer drained, as for
    the table renames beside it."""
    wanted = vector_index_ddl.index_type(dimensions)
    client = ch or _default_client()
    count = await client.query_one(_ROWS)
    if count is None or type(count.get("rows")) is not int:
        raise ValueError("Cannot establish the index table's row count")
    if count["rows"]:
        await client.execute(TRUNCATE)
    declared = await client.query_one(
        _DECLARED, {"table": vector_index_ddl.INDEX_TABLE, "name": vector_index_ddl.INDEX_NAME}
    )
    if declared is not None and str(declared["type_full"]) == wanted:
        return
    for statement in vector_index_ddl.redeclare_statements(dimensions):
        await client.execute(statement)
