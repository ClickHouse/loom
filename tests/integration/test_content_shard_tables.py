"""The content shards' tables on a ClickHouse of the test's own (LOOM_CH_*), each shard a
database the test makes and drops (docs/architecture/content-shards.md): the runner applies
the set once per database under that database's ledger and leaves the cell's tables alone,
refuses a self-managed database on two hosts before it makes any table, and sets each
table's merge figure again on every run; the files applied from empty leave each table as
the generated schema has it and each view writing to its target, each erasure census row's
predicates read its table, and a shard made before the lexical layout takes it while
`postings` and `term_df` are empty and refuses it, dropping nothing, while either holds a
row; a shard made before `postings` took granularity 2,048 refuses it, dropping nothing,
while `postings` holds a row, and takes it with its rows once they are set aside and moved
back; a run of the queue file cut after its drop applies the file whole when run again;
every statement on a shard runs with the condition cache off and under sequential
consistency; `heads`, `vectors` and `chunk_terms` write compact parts whose forced
lightweight deletes write patch parts; a pass run's `pass_sets` partition drops with no
mutation and a done `hold_waits` row is deleted by key; an original is kept in parts of at
most 64 MiB and streams back whole; a moved table whose key puts other columns ahead of
`doc_key` reads a document's rows through its skip index on `doc_key`; and a namespace's
reads open only its partition, a keyed `vectors` read reads one range of its granule, and
over a stream of merged batches a key of an old version falls in at most two parts of
`segments` or `vectors`; and a failed close of one shard client still closes the others.
Under the ClickHouse-only authority no content database exists."""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest

from scripts.codegen import content_schema
from server.core import ch, pg
from server.core.schema import content_migrate
from server.erasure.store import census
from server.knowledge.store import content_postings as store
from server.settings import settings
from tests.integration._resources import ch_client_from_env

pytestmark = [
    pytest.mark.destructive,
    pytest.mark.lite_differs(
        "content shards are Postgres-mode only: Lite makes no content database"
    ),
    pytest.mark.usefixtures("ch_target_required"),
]

_FORCED = {"lightweight_delete_mode": "lightweight_update_force"}
# A document key from a number, as `heads.doc_key` holds one.
_DOC_KEY = "reinterpretAsFixedString(sipHash128({n}))"
_PARTITIONED = sorted(
    name
    for name, table in content_schema.tables().items()
    if table.clause("PARTITION BY") == "ns_id % 64"
)
_MOVED_NAMES = ("discussion_turns", "document_links", "datasets", "item_links")
# The moved tables whose key puts other columns ahead of `doc_key`, by their skip index on it.
_BY_DOC_KEY = {
    name: index
    for name, table in content_schema.tables().items()
    for index, expression in table.indexes.items()
    if expression.startswith("doc_key TYPE ")
}


async def _migrate(database: str) -> list[str]:
    return await content_migrate.apply_at(settings.ch_host, int(settings.ch_port), database)


@pytest.fixture
async def shard(ch_client: Any) -> AsyncIterator[str]:
    """A content shard database of the test's own, migrated."""
    database = f"cs_{uuid.uuid4().hex[:12]}"
    try:
        await _migrate(database)
        yield database
    finally:
        ch_client.command(f"DROP DATABASE IF EXISTS {database} SYNC")
        await ch.disconnect_content_shard_clients()


def _tables(ch_client: Any, database: str) -> set[str]:
    """The database's tables, its views left out."""
    rows = ch_client.query(
        "SELECT name FROM system.tables WHERE database = {db:String} AND engine NOT LIKE '%View'",
        parameters={"db": database},
    ).result_rows
    return {r[0] for r in rows}


def _ledger(ch_client: Any, database: str) -> dict[str, str]:
    rows = ch_client.query(f"SELECT filename, checksum FROM {database}._migrations FINAL")
    return dict(rows.result_rows)


def _cell_tables(ch_client: Any) -> dict[str, str]:
    """The cell's tables that share a name with a content table, by their definitions."""
    rows = ch_client.query(
        "SELECT name, create_table_query FROM system.tables WHERE database = currentDatabase() "
        "AND name IN {names:Array(String)}",
        parameters={"names": [*_MOVED_NAMES, "heads", "placement", "vectors", "_migrations"]},
    ).result_rows
    return dict(rows)


async def test_migrating_twice_applies_nothing_and_leaves_the_cell_alone(ch_client: Any) -> None:
    cell = _cell_tables(ch_client)
    # The cell holds its own ledger and no shard table.
    assert set(cell) == {*_MOVED_NAMES, "_migrations"}
    database = f"cs_{uuid.uuid4().hex[:12]}"
    files = [f.name for f in content_migrate.migration_files()]
    try:
        assert await _migrate(database) == files
        assert await _migrate(database) == []
        assert sorted(_ledger(ch_client, database)) == files
    finally:
        ch_client.command(f"DROP DATABASE IF EXISTS {database} SYNC")
        await ch.disconnect_content_shard_clients()
    assert _cell_tables(ch_client) == cell


async def test_two_shard_databases_each_hold_their_tables_under_their_own_ledger(
    ch_client: Any,
) -> None:
    databases = [f"cs_{uuid.uuid4().hex[:12]}" for _ in range(2)]
    try:
        for database in databases:
            await _migrate(database)
        first, second = (_tables(ch_client, d) for d in databases)
        assert first == second
        assert {"_migrations", "placement", "heads", "vector_codes", *_MOVED_NAMES} <= first
        assert _ledger(ch_client, databases[0]) == _ledger(ch_client, databases[1])
        ch_client.command(f"DELETE FROM {databases[0]}._migrations WHERE filename != ''")
        # One database's ledger is its own: the other applies nothing again.
        assert await _migrate(databases[1]) == []
    finally:
        for database in databases:
            ch_client.command(f"DROP DATABASE IF EXISTS {database} SYNC")
        await ch.disconnect_content_shard_clients()


async def test_a_failed_shard_client_close_still_closes_the_others(ch_client: Any) -> None:
    databases = [f"cs_{uuid.uuid4().hex[:12]}" for _ in range(2)]
    clients: list[ch.ContentShardClient] = []
    try:
        for database in databases:
            ch_client.command(f"CREATE DATABASE {database}")
            client = await ch.content_shard_client(
                settings.ch_host, int(settings.ch_port), database
            )
            assert await client.query_one("SELECT 1 AS one") == {"one": 1}
            clients.append(client)
        first, second = clients

        async def fails() -> None:
            raise OSError("closing failed")

        first.disconnect = fails  # type: ignore[method-assign]
        with pytest.raises(OSError, match="closing failed"):
            await ch.disconnect_content_shard_clients()
        assert (first.connected, second.connected) == (True, False)
    finally:
        for client in clients:
            await ch.CHClient.disconnect(client)
        for database in databases:
            ch_client.command(f"DROP DATABASE IF EXISTS {database} SYNC")
        await ch.disconnect_content_shard_clients()


async def test_every_run_sets_the_merge_figure_to_the_writer_services_pool(
    ch_client: Any, shard: str
) -> None:
    free = _free_entries(ch_client)
    # A table made on a service of another pool keeps its figure until a run sets it again.
    other = 2 if free == 1 else 1
    ch_client.command(
        f"ALTER TABLE {shard}.vectors MODIFY SETTING "
        f"number_of_free_entries_in_pool_to_lower_max_size_of_merge = {other}"
    )
    assert await _migrate(shard) == []
    for table in _tables(ch_client, shard) - {"_migrations"}:
        query = _create_query(ch_client, shard, table)
        assert f"number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free}" in query


async def test_every_statement_on_a_shard_runs_as_a_decision(ch_client: Any, shard: str) -> None:
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    # Every statement Loom sends carries a log comment; the driver's own reads as it
    # connects, before it takes the client's settings, carry none.
    rows = ch_client.query(
        "SELECT query_kind, Settings['use_query_condition_cache'], "
        "Settings['select_sequential_consistency'] FROM system.query_log "
        "WHERE current_database = {db:String} AND type = 'QueryFinish' "
        "AND event_date >= yesterday() AND log_comment != ''",
        parameters={"db": shard},
    ).result_rows
    # The migration's DDL, its ledger reads and insert, each sent by the shard's client.
    assert {kind for kind, _, _ in rows} >= {"Create", "Alter", "Select", "Insert"}
    assert {(cache, consistency) for _, cache, consistency in rows} == {("0", "1")}


def _type(definition: str) -> str:
    """A column's type from its definition in `content_schema`: the text before its default,
    `EPHEMERAL` or codec."""
    return re.split(r" DEFAULT | EPHEMERAL| CODEC\(", definition)[0]


async def test_the_tables_are_the_generated_schemas(ch_client: Any, shard: str) -> None:
    """Applied from empty, the files leave each table as `schemas/content_schema.sql` has it:
    its columns in order with their types, its sort key, partition key and engine, and each
    materialized view writing to its target table."""
    found = {
        table: (str(engine), str(key), str(partition))
        for table, engine, key, partition in ch_client.query(
            "SELECT name, engine, sorting_key, partition_key FROM system.tables "
            "WHERE database = {db:String} AND name != '_migrations' "
            "AND engine NOT LIKE '%View'",
            parameters={"db": shard},
        ).result_rows
    }
    views = dict(
        ch_client.query(
            "SELECT name, create_table_query FROM system.tables "
            "WHERE database = {db:String} AND engine = 'MaterializedView'",
            parameters={"db": shard},
        ).result_rows
    )
    made = content_schema.views()
    assert set(views) == set(made)
    for view, statement in made.items():
        target = re.search(r" TO (\w+)\n", statement)
        assert target and f" TO {shard}.{target[1]}" in views[view], view
    want = content_schema.tables()
    assert set(found) == set(want)
    for table, definition in want.items():
        engine, key, partition = found[table]
        assert engine == definition.clause("ENGINE =").split("(")[0], table
        assert key == definition.clause("ORDER BY").strip("()"), table
        assert partition == definition.clause("PARTITION BY"), table
        columns = ch_client.query(
            "SELECT name, type FROM system.columns WHERE database = {db:String} "
            "AND table = {t:String} ORDER BY position",
            parameters={"db": shard, "t": table},
        ).result_rows
        assert [(str(n), str(t)) for n, t in columns] == [
            (n, _type(d)) for n, d in definition.columns.items()
        ], table
        granularity = definition.settings.get("index_granularity")
        if granularity:
            query = _create_query(ch_client, shard, table)
            assert f"index_granularity = {granularity}," in query, table
    # The lexical layout: postings and pairs by level and the first 8 bytes of the document
    # key, term counts by the same level, and each chunk's terms at vectors' granularity.
    assert found["postings"][1] == "org_id, ns_id, term, level, doc_key8, content_version, chunk"
    assert found["pair_postings"] == found["postings"]
    assert found["term_df"][1] == "org_id, ns_id, term, level"
    assert found["chunk_terms"][1] == "content_version, org_id, ns_id, doc_key, chunk"


# Every parameter a content census predicate binds.
_CENSUS_PARAMS = {
    "ns_id": 5,
    "org_id": 1,
    "ns": "docs",
    "uid": "u-1",
    "person_addresses": [],
    "person_asserters": [],
    "person_keys": [],
    "spellings": [],
}


def test_every_census_predicate_reads_its_table(shard: str) -> None:
    """Each content census row's namespace and user predicates run on its table as the
    shard holds it: a posting's user predicate reads the heads' keys cut to 8 bytes."""
    client = ch_client_from_env(database=shard)
    try:
        heads = (
            "INSERT INTO heads (org_id, ns_id, doc_key, content_version, user_id) "
            f"SELECT 1, 5, {_DOC_KEY.format(n='number')}, number, 'u-' || toString(number % 2)"
            " FROM numbers(4)"
        )
        client.command(heads)
        client.command(
            "INSERT INTO postings (org_id, ns_id, term, level, doc_key8, content_version) "
            f"SELECT 1, 5, 7, 0, {store.DOC_KEY8.format(_DOC_KEY.format(n='number'))}, number"
            " FROM numbers(4)"
        )
        for row in census.CONTENT_SHARD_SUBSTRATES:
            table = row.table.removeprefix("content.")
            where = " AND ".join(f"({p})" for p in (row.ns_pred, row.user_pred) if p)
            sql = f"SELECT count() FROM {table} WHERE {where}"
            found = client.query(sql, parameters=_CENSUS_PARAMS).result_rows[0][0]
            # The user's two heads and their postings; no other table holds a row here.
            want = 2 if table in ("heads", "postings") else 0
            assert found == want, (table, found)
    finally:
        client.close()


# A row of each table the lexical layout makes again, in the layout before it.
_OLD_ROWS = {
    "postings": "(org_id, ns_id, term, bucket, doc_key, content_version, chunk) "
    "VALUES (1, 5, 7, 0, toFixedString('k', 16), 1, 0)",
    "term_df": "(org_id, ns_id, term, bucket, chunks, postings) VALUES (1, 5, 7, 0, 1, 1)",
}


async def test_a_shard_with_postings_or_term_counts_refuses_the_lexical_layout(
    ch_client: Any,
) -> None:
    """A shard migrated before the lexical layout takes it while `postings` and `term_df`
    are empty, and refuses it, dropping nothing, while either holds a row."""
    files = content_migrate.migration_files()
    [layout] = [f.name for f in files if f.name.endswith("_lexical_layout.sql")]
    database = f"cs_{uuid.uuid4().hex[:12]}"
    try:
        before = [f for f in files if f.name < layout]
        await content_migrate.apply_at(settings.ch_host, int(settings.ch_port), database, before)
        for table, row in _OLD_ROWS.items():
            ch_client.command(f"INSERT INTO {database}.{table} {row}")
            with pytest.raises(Exception, match="hold rows"):
                await _migrate(database)
            assert layout not in _ledger(ch_client, database)
            count = ch_client.query(f"SELECT count() FROM {database}.{table}").result_rows
            assert count == [(1,)], table
            assert "bucket" in _create_query(ch_client, database, table)
            assert "chunk_terms" not in _tables(ch_client, database)
            ch_client.command(f"TRUNCATE TABLE {database}.{table}")
        # Both empty: the layout applies, and leaves the tables as a shard made from empty.
        assert await _migrate(database) == [f.name for f in files if f.name >= layout]
        assert sorted(_ledger(ch_client, database)) == [f.name for f in files]
        for table in ("postings", "term_df", "chunk_terms"):
            want = content_schema.tables()[table].clause("ORDER BY")
            assert f"ORDER BY {want}" in _create_query(ch_client, database, table), table
        assert await _migrate(database) == []
    finally:
        ch_client.command(f"DROP DATABASE IF EXISTS {database} SYNC")
        await ch.disconnect_content_shard_clients()


# Postings in the lexical layout's columns, over a few granules at either granularity.
_POSTINGS = (
    "INSERT INTO {db}.postings (org_id, ns_id, term, level, doc_key8, content_version, chunk, "
    "term_count, chunk_length, group_index) "
    "SELECT 1, 5, number % 3, number % 1024, sipHash64(number), number, 0, 1 + number % 4, "
    "100 + number % 50, number % 7 FROM numbers(6144)"
)
# The operator's step on a refused shard (docs/architecture/content-shards.md#the-schema):
# the table renamed aside, the files applied with no `postings`, the rows copied back, and
# on a failed copy the table emptied before the copy runs again.
_ASIDE = "RENAME TABLE {db}.postings TO {db}.postings_kept"
_COPY = "INSERT INTO {db}.postings SELECT * FROM {db}.postings_kept"
_EMPTY = "TRUNCATE TABLE {db}.postings SETTINGS max_table_size_to_drop = 0"
_DROP = "DROP TABLE {db}.postings_kept SETTINGS max_table_size_to_drop = 0"


def _postings(ch_client: Any, database: str) -> list[Any]:
    return list(ch_client.query(f"SELECT * FROM {database}.postings ORDER BY ALL").result_rows)


def _granules(ch_client: Any, database: str) -> int:
    """The granules of `postings` a read of the namespace's postings starts from."""
    sql = f"SELECT * FROM {database}.postings WHERE org_id = 1 AND ns_id = 5"
    return int(_indexes(ch_client, sql)["PrimaryKey"]["Initial Granules"])


async def test_a_shard_with_postings_refuses_granularity_2048_until_they_are_set_aside(
    ch_client: Any,
) -> None:
    """A shard migrated before `postings` took granularity 2,048 refuses it, dropping
    nothing, while `postings` holds a row, and takes it with every row once the rows are
    moved aside and back, the table emptied before a failed copy runs again."""
    files = content_migrate.migration_files()
    [step] = [f.name for f in files if f.name.endswith("_postings_granularity.sql")]
    database = f"cs_{uuid.uuid4().hex[:12]}"
    try:
        before = [f for f in files if f.name < step]
        await content_migrate.apply_at(settings.ch_host, int(settings.ch_port), database, before)
        assert "index_granularity = 1024," in _create_query(ch_client, database, "postings")
        ch_client.command(_POSTINGS.format(db=database))
        rows = _postings(ch_client, database)
        assert len(rows) == 6144
        # One part of 6,144 rows: six granules of 1,024.
        assert _granules(ch_client, database) == 6
        with pytest.raises(Exception, match="postings hold rows"):
            await _migrate(database)
        assert step not in _ledger(ch_client, database)
        assert "index_granularity = 1024," in _create_query(ch_client, database, "postings")
        assert _postings(ch_client, database) == rows
        ch_client.command(_ASIDE.format(db=database))
        assert await _migrate(database) == [f.name for f in files if f.name >= step]
        # A copy that finished and still reported failure: run again, it copies every row
        # twice, so the step empties the table first.
        ch_client.command(_COPY.format(db=database))
        ch_client.command(_COPY.format(db=database))
        assert len(_postings(ch_client, database)) == 2 * len(rows)
        for statement in (_EMPTY, _COPY, _DROP):
            ch_client.command(statement.format(db=database))
        assert "index_granularity = 2048," in _create_query(ch_client, database, "postings")
        assert _postings(ch_client, database) == rows
        # The same rows in three granules of 2,048.
        assert _granules(ch_client, database) == 3
        assert sorted(_ledger(ch_client, database)) == [f.name for f in files]
        assert await _migrate(database) == []
    finally:
        ch_client.command(f"DROP DATABASE IF EXISTS {database} SYNC")
        await ch.disconnect_content_shard_clients()


async def test_the_queue_file_cut_after_its_drop_completes_when_run_again(
    ch_client: Any,
) -> None:
    """A run of `015_embed_queue_by_time.sql` cut after it dropped `embed_queue` and before
    it made the table again leaves no ledger row: the next run applies the file from the
    top, its refusal counting the empty table its first statement made, and leaves the queue
    keyed as a shard made from empty."""
    files = content_migrate.migration_files()
    [step] = [f for f in files if f.name.endswith("_embed_queue_by_time.sql")]
    database = f"cs_{uuid.uuid4().hex[:12]}"
    try:
        before = [f for f in files if f.name < step.name]
        await content_migrate.apply_at(settings.ch_host, int(settings.ch_port), database, before)
        assert "ORDER BY (org_id, ns_id," in _create_query(ch_client, database, "embed_queue")
        client = await ch.content_shard_client(settings.ch_host, int(settings.ch_port), database)
        made, refusal, drop, _ = content_migrate.statements(step.read_text(), 0)
        for statement in (made, refusal, drop):
            await client.execute(statement)
        assert "embed_queue" not in _tables(ch_client, database)
        assert step.name not in _ledger(ch_client, database)
        assert await _migrate(database) == [f.name for f in files if f.name >= step.name]
        want = content_schema.tables()["embed_queue"].clause("ORDER BY")
        assert f"ORDER BY {want}" in _create_query(ch_client, database, "embed_queue")
        assert sorted(_ledger(ch_client, database)) == [f.name for f in files]
    finally:
        ch_client.command(f"DROP DATABASE IF EXISTS {database} SYNC")
        await ch.disconnect_content_shard_clients()


@pytest.mark.parametrize(
    "hosts",
    [(("s1", "r0"), ("s1", "r1")), (("s1", "r0"), ("s2", "r0"))],
    ids=["replicas", "shards"],
)
async def test_a_self_managed_database_on_two_hosts_is_refused(
    ch_client: Any, hosts: tuple[tuple[str, str], ...]
) -> None:
    path = f"/loom_test/content/{uuid.uuid4().hex[:12]}"
    databases = [f"cs_{uuid.uuid4().hex[:12]}" for _ in hosts]
    try:
        for database, (shard, replica) in zip(databases, hosts, strict=True):
            ch_client.command(
                f"CREATE DATABASE {database} ENGINE = Replicated('{path}', '{shard}', '{replica}')"
            )
        with pytest.raises(content_migrate.ContentShardReplicated, match="on 2 hosts"):
            await _migrate(databases[0])
        assert _tables(ch_client, databases[0]) == set()
        assert _tables(ch_client, databases[1]) == set()
    finally:
        for database in databases:
            ch_client.command(f"DROP DATABASE IF EXISTS {database} SYNC")
        await ch.disconnect_content_shard_clients()


def _create_query(ch_client: Any, database: str, table: str) -> str:
    return str(
        ch_client.query(
            "SELECT create_table_query FROM system.tables WHERE database = {db:String} "
            "AND name = {t:String}",
            parameters={"db": database, "t": table},
        ).result_rows[0][0]
    )


def _active_parts(ch_client: Any, database: str, table: str) -> list[tuple[str, str, int]]:
    return [
        (str(name), str(kind), int(rows))
        for name, kind, rows in ch_client.query(
            "SELECT name, part_type, rows FROM system.parts WHERE database = {db:String} "
            "AND table = {t:String} AND active ORDER BY name",
            parameters={"db": database, "t": table},
        ).result_rows
    ]


def _mutations(ch_client: Any, database: str) -> int:
    return int(
        ch_client.query(
            "SELECT count() FROM system.mutations WHERE database = {db:String}",
            parameters={"db": database},
        ).result_rows[0][0]
    )


def _free_entries(ch_client: Any) -> int:
    pool = int(
        ch_client.query(
            "SELECT value FROM system.metrics WHERE metric = 'BackgroundMergesAndMutationsPoolSize'"
        ).result_rows[0][0]
    )
    return max(pool - content_migrate.MERGES_AT_CEILING, 0)


def test_the_settings_hold_and_heads_and_vectors_write_compact_parts(
    ch_client: Any, shard: str
) -> None:
    free = _free_entries(ch_client)
    for table in _tables(ch_client, shard) - {"_migrations"}:
        query = _create_query(ch_client, shard, table)
        ceiling = {"heads": 8, "postings": 128, "pair_postings": 128}.get(table, 4) << 30
        assert f"max_bytes_to_merge_at_max_space_in_pool = {ceiling}" in query, table
        assert f"number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free}" in query
        assert "primary_key_lazy_load = 0" in query, table
        assert "prewarm_mark_cache" not in query and "cache_populated_by_fetch" not in query
    for table, ceiling in (("heads", 8), ("vectors", 4)):
        query = _create_query(ch_client, shard, table)
        assert f"merge_max_bytes_to_prewarm_cache = {ceiling << 30}" in query, table
        assert f"merge_total_max_bytes_to_prewarm_cache = {6 * ceiling << 30}" in query, table
    for table in ("heads", "vectors", "chunk_terms"):
        for _ in range(2):
            ch_client.command(
                f"INSERT INTO {shard}.{table} (org_id, ns_id, doc_key, content_version) "
                f"SELECT 1, 5, {_DOC_KEY.format(n='number')}, 1 FROM numbers(100)"
            )
        ch_client.command(f"OPTIMIZE TABLE {shard}.{table} FINAL")
        parts = _active_parts(ch_client, shard, table)
        assert [kind for _, kind, _ in parts] == ["Compact"], (table, parts)


@pytest.mark.parametrize("table", ["heads", "vectors", "chunk_terms"])
def test_a_forced_lightweight_delete_writes_a_patch_part_a_merge_folds_in(
    ch_client: Any, shard: str, table: str
) -> None:
    ch_client.command(
        f"INSERT INTO {shard}.{table} (org_id, ns_id, doc_key, content_version) "
        f"SELECT 1, 5, {_DOC_KEY.format(n='number')}, 1 FROM numbers(10)"
    )
    [(written, _, _)] = _active_parts(ch_client, shard, table)
    gone = _DOC_KEY.format(n="toUInt64(3)")
    ch_client.command(
        f"DELETE FROM {shard}.{table} WHERE content_version = 1 AND org_id = 1 AND ns_id = 5 "
        f"AND doc_key = {gone}",
        settings=_FORCED,
    )
    parts = _active_parts(ch_client, shard, table)
    assert written in [name for name, _, _ in parts]
    assert [name for name, _, _ in parts if name.startswith("patch-")], parts
    assert _mutations(ch_client, shard) == 0
    count = f"SELECT count() FROM {shard}.{table} WHERE doc_key = {gone}"
    assert ch_client.query(count).result_rows[0][0] == 0
    ch_client.command(f"OPTIMIZE TABLE {shard}.{table} FINAL")
    merged = [p for p in _active_parts(ch_client, shard, table) if not p[0].startswith("patch-")]
    assert [rows for _, _, rows in merged] == [9]


def test_a_runs_pass_sets_drop_and_done_hold_waits_go_by_key(ch_client: Any, shard: str) -> None:
    for run in (1, 2):
        ch_client.command(
            f"INSERT INTO {shard}.pass_sets (org_id, ns_id, run, kind, doc_key) "
            f"SELECT 1, 5, {run}, 'version', {_DOC_KEY.format(n='number')} FROM numbers(5)"
        )
    ch_client.command(f"ALTER TABLE {shard}.pass_sets DROP PARTITION 1")
    runs = ch_client.query(f"SELECT DISTINCT run FROM {shard}.pass_sets").result_rows
    assert runs == [(2,)]
    assert _mutations(ch_client, shard) == 0
    assert "TTL toDateTime(ins_time) + toIntervalDay(30)" in _create_query(
        ch_client, shard, "pass_sets"
    )
    assert "TTL" not in _create_query(ch_client, shard, "hold_waits")
    key = f"1, 5, 7, toUUID('{uuid.uuid4()}'), {_DOC_KEY.format(n='toUInt64(1)')}"
    columns = "org_id, ns_id, hold, erasure, doc_key, done, ins_time"
    ch_client.command(
        f"INSERT INTO {shard}.hold_waits ({columns}) VALUES ({key}, 0, now64(3) - INTERVAL 92 DAY)"
    )
    # The hold's release writes the done version; 90 days after it the compaction pass
    # names the done keys, then deletes every version of each.
    ch_client.command(
        f"INSERT INTO {shard}.hold_waits ({columns}) VALUES ({key}, 1, now64(3) - INTERVAL 91 DAY)"
    )
    final = f"SELECT done FROM {shard}.hold_waits FINAL"
    assert ch_client.query(final).result_rows == [(1,)]
    done = ch_client.query(
        f"SELECT org_id, ns_id, hold, toString(erasure), hex(doc_key) FROM {shard}.hold_waits "
        "FINAL WHERE done = 1 AND ins_time < now64(3) - INTERVAL 90 DAY"
    ).result_rows
    named = ", ".join(f"({o}, {n}, {h}, toUUID('{e}'), unhex('{d}'))" for o, n, h, e, d in done)
    ch_client.command(
        f"DELETE FROM {shard}.hold_waits WHERE (org_id, ns_id, hold, erasure, doc_key) IN ({named})"
    )
    assert ch_client.query(final).result_rows == []
    assert ch_client.query(f"SELECT count() FROM {shard}.hold_waits").result_rows == [(0,)]


_MiB = 1 << 20
_BLOB_COLUMNS = ["org_id", "ns_id", "sha256", "hold_no", "part", "data", "size"]
_BLOB_COLUMNS += ["org", "namespace"]


def _put_original(ch_client: Any, shard: str, data: bytes, hold: int) -> str:
    """`data` inserted into `document_blobs` in parts of at most 64 MiB, one insert a part,
    so no insert carries more than a part. Its hex SHA-256."""
    digest = hashlib.sha256(data).hexdigest()
    step = 64 * _MiB
    for n, start in enumerate(range(0, len(data), step)):
        row = [1, 5, digest, hold, n, data[start : start + step], len(data), "acme", "team"]
        ch_client.insert(f"{shard}.document_blobs", [row], column_names=_BLOB_COLUMNS)
    return digest


async def _streamed(shard: str, digest: str, hold: int) -> tuple[int, str]:
    """An original streamed back through the shard's client, its parts in `part` order: its
    length and hex SHA-256."""
    c = await ch.content_shard_client(settings.ch_host, int(settings.ch_port), shard)
    whole, size = hashlib.sha256(), 0
    sql = (
        "SELECT data FROM document_blobs WHERE org_id = 1 AND ns_id = 5 "
        "AND sha256 = {sha:FixedString(64)} AND hold_no = {hold:UInt32} "
        "ORDER BY part FORMAT RawBLOB"
    )
    async with c.raw_stream(sql, {"sha": digest, "hold": hold}) as stream:
        async for chunk in stream:
            whole.update(chunk)
            size += len(chunk)
    return size, whole.hexdigest()


async def test_an_original_is_kept_in_64_mib_parts_and_streams_back_whole(
    ch_client: Any, shard: str
) -> None:
    upload = os.urandom(64 * _MiB)
    # A retried batch stores the upload again: the merge keeps one whole row.
    for _ in range(2):
        sealed = _put_original(ch_client, shard, upload, hold=0)
    ch_client.command(f"OPTIMIZE TABLE {shard}.document_blobs FINAL")
    recording = os.urandom(200 * _MiB)  # a held recording
    held = _put_original(ch_client, shard, recording, hold=3)
    parts = ch_client.query(
        f"SELECT hold_no, part, length(data), size FROM {shard}.document_blobs "
        "ORDER BY hold_no, part"
    ).result_rows
    assert parts == [
        (0, 0, 64 * _MiB, 64 * _MiB),
        *((3, n, 64 * _MiB, 200 * _MiB) for n in range(3)),
        (3, 3, 8 * _MiB, 200 * _MiB),
    ]
    assert await _streamed(shard, sealed, 0) == (64 * _MiB, sealed)
    assert await _streamed(shard, held, 3) == (200 * _MiB, held)


def _indexes(ch_client: Any, sql: str) -> dict[str, dict[str, Any]]:
    """`EXPLAIN indexes = 1`'s index entries of the one table `sql` reads, by type (a skip
    index by its name)."""
    # A document key in a condition is binary: the plan is read as bytes.
    [(raw,)] = ch_client.query(
        f"EXPLAIN json = 1, indexes = 1 {sql}", query_formats={"String": "bytes"}
    ).result_rows
    found: dict[str, dict[str, Any]] = {}

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for entry in node.get("Indexes", ()):
                found[entry.get("Name") or entry["Type"]] = entry
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(json.loads(raw.decode("utf-8", "replace"), strict=False))
    return found


@pytest.mark.parametrize("table", _PARTITIONED)
def test_a_namespaces_read_opens_only_its_partition(ch_client: Any, shard: str, table: str) -> None:
    # One block of 64 namespaces and namespace 69, which shares 5's partition: one part
    # in each partition.
    ch_client.command(
        f"INSERT INTO {shard}.{table} (org_id, ns_id) "
        "SELECT 1, ns FROM numbers(650) ARRAY JOIN [toUInt64(number % 64), 69] AS ns"
    )
    assert len(_active_parts(ch_client, shard, table)) == 64
    for where, partitions in (
        ("ns_id = 5", 1),
        ("ns_id IN (5, 6, 7)", 3),
        ("(org_id, ns_id) IN ((1, 5), (1, 69))", 1),
        ("(org_id, ns_id) IN ((1, 5), (1, 6))", 2),
    ):
        found = _indexes(ch_client, f"SELECT count() FROM {shard}.{table} WHERE {where}")
        assert found["Partition"]["Selected Parts"] == partitions, (table, where)


@pytest.mark.parametrize("table", sorted(_BY_DOC_KEY))
def test_a_documents_rows_are_read_through_the_index_on_its_key(
    ch_client: Any, shard: str, table: str
) -> None:
    # One row a document, ordered by the key column after (org_id, ns_id), so a document's
    # row may sit in any granule of the namespace's range: eight of the index's granules,
    # so a read selects at most a quarter of the table's with one false positive. A key
    # without `doc_key` takes a distinct last column, so that no row replaces another.
    schema = content_schema.tables()[table]
    key = [c.strip() for c in schema.clause("ORDER BY").strip("()").split(",")]
    spans = int(schema.indexes[_BY_DOC_KEY[table]].rpartition(" GRANULARITY ")[2])
    rows = 8 * spans * int(schema.settings["index_granularity"])
    columns, values = ["doc_key", key[2]], [_DOC_KEY.format(n="number"), "number % 1000"]
    if "doc_key" not in key:
        columns, values = [*columns, key[-1]], [*values, "number"]
    ch_client.command(
        f"INSERT INTO {shard}.{table} (org_id, ns_id, {', '.join(columns)}) "
        f"SELECT 1, 5, {', '.join(values)} FROM numbers({rows})"
    )
    found = _indexes(
        ch_client,
        f"SELECT count() FROM {shard}.{table} WHERE org_id = 1 AND ns_id = 5 "
        f"AND doc_key = {_DOC_KEY.format(n='toUInt64(4242)')}",
    )
    index = found[_BY_DOC_KEY[table]]
    assert index["Selected Granules"] * 4 <= index["Initial Granules"], (table, index)


def _candidate(shard: str, version: int, chunk: int) -> str:
    """A rescoring read of one candidate, as the code row names it."""
    return (
        f"SELECT vector FROM {shard}.vectors WHERE content_version = {version} AND org_id = 1 "
        f"AND ns_id = 5 AND doc_key = {_DOC_KEY.format(n=f'toUInt64({version})')} "
        f"AND chunk = {chunk} AND model = 'm'"
    )


def _rows(version: str, chunk: str, count: int, where: str = "1") -> str:
    """`count` rows of `vectors` in namespace 5 under model `m`, each row's version and
    chunk computed from `number`, a version's document key from its number."""
    return (
        "(org_id, ns_id, doc_key, content_version, chunk, model) "
        f"SELECT 1, 5, {_DOC_KEY.format(n='v')}, v, c, 'm' "
        f"FROM (SELECT {version} AS v, {chunk} AS c FROM numbers({count})) WHERE {where}"
    )


def test_a_candidates_keyed_vectors_read_is_one_range_of_its_granule(
    ch_client: Any, shard: str
) -> None:
    ch_client.command(
        f"INSERT INTO {shard}.vectors {_rows('1000 + intDiv(number, 4)', 'number % 4', 4000)}"
    )
    # Four rows a version, two versions a granule. Nearly every mark starts a new version,
    # so the primary index in memory holds the version alone, and a granule's range closes
    # on the next mark's: a version whose rows start a granule matches the granule before
    # it too. Either way the read is one range, found by binary search.
    for version in range(1200, 1204):
        for chunk in range(4):
            found = _indexes(ch_client, _candidate(shard, version, chunk))["PrimaryKey"]
            assert found["Search Algorithm"] == "binary search", found
            assert found["Selected Parts"] == 1, found
            starts_a_granule = (version - 1000) % 2 == 0
            assert found["Selected Granules"] == (2 if starts_a_granule else 1), (version, found)


_BATCHES, _BATCHES_A_PART = 30, 5


def _batch(table: str, batch: int) -> list[str]:
    """The rows a writer's batch inserts into `table`: 20 versions of four chunks each, at
    versions rising with the batch. A batch's segments are its own, in namespaces 5, 6 and
    69 (in 5's partition); `vectors` holds namespace 5's, and each batch embeds chunks 2
    and 3 of its last three versions in the next batch."""
    first = 10_000 + batch * 100
    if table == "segments":
        return [
            "(org_id, ns_id, doc_key, content_version, chunk) "
            f"SELECT 1, ns, {_DOC_KEY.format(n='v')}, v, c FROM (SELECT {first} + "
            "intDiv(number, 4) AS v, number % 4 AS c FROM numbers(80)) "
            "ARRAY JOIN [5, 6, 69] AS ns"
        ]
    own = _rows(
        f"{first} + intDiv(number, 4)",
        "number % 4",
        80,
        where=f"NOT (v >= {first + 17} AND c >= 2)",
    )
    if not batch:
        return [own]
    return [own, _rows(f"{first - 100 + 17} + intDiv(number, 2)", "2 + number % 2", 6)]


def _stream(ch_client: Any, shard: str, table: str = "vectors") -> None:
    """`table` filled by a writer's batches (`_batch`) and merged five batches a part, so
    neighbouring `vectors` parts' versions overlap by the chunks a later batch embedded."""
    ch_client.command(f"SYSTEM STOP MERGES {shard}.{table}")
    stage = f"{shard}.{table}_stage"
    ch_client.command(f"CREATE TABLE {stage} AS {shard}.{table}")
    partitions = ("5", "6") if table == "segments" else ("5",)
    for start in range(0, _BATCHES, _BATCHES_A_PART):
        for batch in range(start, start + _BATCHES_A_PART):
            for rows in _batch(table, batch):
                ch_client.command(f"INSERT INTO {stage} {rows}")
        ch_client.command(f"OPTIMIZE TABLE {stage} FINAL")
        for partition in partitions:
            ch_client.command(
                f"ALTER TABLE {shard}.{table} ATTACH PARTITION ID '{partition}' FROM {stage}"
            )
        ch_client.command(f"TRUNCATE TABLE {stage}")
    ch_client.command(f"DROP TABLE {stage} SYNC")
    levels = ch_client.query(
        "SELECT level FROM system.parts WHERE database = {db:String} "
        "AND table = {t:String} AND active",
        parameters={"db": shard, "t": table},
    ).result_rows
    assert len(levels) == len(partitions) * _BATCHES // _BATCHES_A_PART
    assert all(level >= 1 for (level,) in levels), levels  # each part a merge


def test_a_page_read_of_old_segments_opens_one_partition_and_two_parts_a_key(
    ch_client: Any, shard: str
) -> None:
    _stream(ch_client, shard, "segments")
    keys = ch_client.query(
        f"SELECT content_version, chunk FROM {shard}.segments WHERE ns_id = 5 "
        "AND content_version < 12000 ORDER BY cityHash64(content_version, chunk) LIMIT 20"
    ).result_rows
    assert len(keys) == 20

    def key(version: int) -> str:
        return f"({version}, 1, 5, {_DOC_KEY.format(n=f'toUInt64({version})')})"

    # The final page's read, from its candidates' keys: namespace 6's partition is pruned.
    page = _indexes(
        ch_client,
        f"SELECT enc FROM {shard}.segments WHERE (content_version, org_id, ns_id, doc_key) "
        f"IN ({', '.join(key(v) for v, _ in keys)})",
    )
    assert page["Partition"]["Selected Parts"] == _BATCHES // _BATCHES_A_PART, page
    # Each key falls in the part of its batch.
    spans = [
        _indexes(
            ch_client,
            f"SELECT enc FROM {shard}.segments WHERE content_version = {v} AND org_id = 1 "
            f"AND ns_id = 5 AND doc_key = {_DOC_KEY.format(n=f'toUInt64({v})')} AND chunk = {c}",
        )["PrimaryKey"]["Selected Parts"]
        for v, c in keys
    ]
    assert max(spans) <= 2, spans


def test_a_key_of_an_old_version_falls_in_at_most_two_merged_parts(
    ch_client: Any, shard: str
) -> None:
    _stream(ch_client, shard)
    keys = ch_client.query(
        f"SELECT content_version, chunk FROM {shard}.vectors WHERE content_version < 12000 "
        "ORDER BY cityHash64(content_version, chunk) LIMIT 200"
    ).result_rows
    assert len(keys) == 200
    # Each part holds a run of versions, so a key falls in the part of its batch, and in
    # its neighbour too where a later batch embedded some of its version's chunks.
    spans = [
        _indexes(ch_client, _candidate(shard, v, c))["PrimaryKey"]["Selected Parts"]
        for v, c in keys
    ]
    assert max(spans) <= 2, spans


def test_a_delete_of_a_version_removes_its_rows_from_both_parts(ch_client: Any, shard: str) -> None:
    _stream(ch_client, shard)
    total = f"SELECT count() FROM {shard}.vectors"
    [(before,)] = ch_client.query(total).result_rows
    # The last version of the fifth batch, whose chunks 2 and 3 the sixth batch embedded.
    version = 10_000 + 4 * 100 + 19
    rows = (
        f"SELECT count(), uniqExact(_part) FROM {shard}.vectors WHERE content_version = {version}"
    )
    assert ch_client.query(rows).result_rows == [(4, 2)]
    ch_client.command(
        f"DELETE FROM {shard}.vectors WHERE (content_version, org_id, ns_id, doc_key) IN "
        f"(({version}, 1, 5, {_DOC_KEY.format(n=f'toUInt64({version})')}))",
        settings=_FORCED,
    )
    assert ch_client.query(rows).result_rows == [(0, 0)]
    assert ch_client.query(total).result_rows == [(before - 4,)]
    assert _mutations(ch_client, shard) == 0


@pytest.fixture
def clickhouse_only() -> Iterator[None]:
    if pg.enabled():
        pytest.skip("asserts the ClickHouse-only authority")
    yield


@pytest.mark.usefixtures("clickhouse_only")
def test_clickhouse_only_makes_no_content_database(ch_client: Any) -> None:
    rows = ch_client.query(
        "SELECT DISTINCT database FROM system.tables WHERE name IN ('placement', 'heads', "
        "'vector_codes') AND NOT startsWith(database, 'cs_')"
    ).result_rows
    assert rows == []
