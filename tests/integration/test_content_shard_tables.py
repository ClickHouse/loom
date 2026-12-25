"""The content shards' tables on a ClickHouse of the test's own (LOOM_CH_*), each shard a
database the test makes and drops (docs/architecture/content-shards.md): the runner applies
the set once per database under that database's ledger and leaves the cell's tables alone,
refuses a self-managed database with two replicas before it makes any table, and sets each
table's merge figure again on every run; every statement on a shard runs with the condition
cache off and under sequential consistency; `heads` and `vectors` write compact parts whose
forced lightweight deletes write patch parts; a pass run's `pass_sets` partition drops with
no mutation and a done `hold_waits` row is deleted by key; and a namespace's reads open only
its partition, a keyed `segments` read skips the parts that lack the document, a keyed
`vectors` read reads one range of its granule, and over a stream of merged batches a key of
an old version falls in at most two parts. Under the ClickHouse-only authority no content
database exists."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest

from server.core import ch, pg
from server.core.schema import content_migrate
from server.settings import settings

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
_PARTITIONED = ("heads", "segments", "vectors", "vector_codes", "postings")
_MOVED_NAMES = ("discussion_turns", "document_links", "datasets", "item_links")


async def _migrate(database: str) -> list[str]:
    return await content_migrate.apply(settings.ch_host, int(settings.ch_port), database)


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
    rows = ch_client.query(
        "SELECT name FROM system.tables WHERE database = {db:String}", parameters={"db": database}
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


async def test_every_run_sets_the_merge_figure_to_the_members_pool(
    ch_client: Any, shard: str
) -> None:
    free = _free_entries(ch_client)
    # A table made on a member of another pool keeps its figure until a run sets it again.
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
    ch_client.command("SYSTEM FLUSH LOGS")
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


async def test_a_self_managed_database_with_two_replicas_is_refused(ch_client: Any) -> None:
    path = f"/loom_test/content/{uuid.uuid4().hex[:12]}"
    replicas = [f"cs_{uuid.uuid4().hex[:12]}" for _ in range(2)]
    try:
        for n, database in enumerate(replicas):
            ch_client.command(
                f"CREATE DATABASE {database} ENGINE = Replicated('{path}', 's1', 'r{n}')"
            )
        with pytest.raises(content_migrate.ContentShardReplicated, match="2 replicas"):
            await _migrate(replicas[0])
        assert _tables(ch_client, replicas[0]) == set()
        assert _tables(ch_client, replicas[1]) == set()
    finally:
        for database in replicas:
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
        ceiling = (1 if table == "heads" else 4) << 30
        assert f"max_bytes_to_merge_at_max_space_in_pool = {ceiling}" in query, table
        assert f"number_of_free_entries_in_pool_to_lower_max_size_of_merge = {free}" in query
        assert "primary_key_lazy_load = 0" in query and "prewarm_mark_cache = 1" in query, table
    vectors = _create_query(ch_client, shard, "vectors")
    assert f"merge_max_bytes_to_prewarm_cache = {4 << 30}" in vectors
    assert f"merge_total_max_bytes_to_prewarm_cache = {24 << 30}" in vectors
    for table in ("heads", "vectors"):
        for _ in range(2):
            ch_client.command(
                f"INSERT INTO {shard}.{table} (org_id, ns_id, doc_key, content_version) "
                f"SELECT 1, 5, {_DOC_KEY.format(n='number')}, 1 FROM numbers(100)"
            )
        ch_client.command(f"OPTIMIZE TABLE {shard}.{table} FINAL")
        parts = _active_parts(ch_client, shard, table)
        assert [kind for _, kind, _ in parts] == ["Compact"], (table, parts)


@pytest.mark.parametrize("table", ["heads", "vectors"])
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
        f"INSERT INTO {shard}.{table} (org_id, ns_id, doc_key) "
        f"SELECT 1, ns, {_DOC_KEY.format(n='number')} FROM numbers(650) "
        "ARRAY JOIN [toUInt64(number % 64), 69] AS ns"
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


def test_a_keyed_segments_read_skips_the_parts_that_lack_the_document(
    ch_client: Any, shard: str
) -> None:
    ch_client.command(f"SYSTEM STOP MERGES {shard}.segments")
    for part in range(4):
        ch_client.command(
            f"INSERT INTO {shard}.segments (org_id, ns_id, doc_key, content_version, chunk) "
            f"SELECT 1, ns, {_DOC_KEY.format(n=f'number + {part * 1000}')}, 1, 0 "
            "FROM numbers(300) ARRAY JOIN [5, 6] AS ns"
        )
    wanted = _DOC_KEY.format(n="toUInt64(2150)")  # in the third insert
    found = _indexes(
        ch_client,
        f"SELECT count() FROM {shard}.segments WHERE org_id = 1 AND ns_id = 5 "
        f"AND doc_key = {wanted}",
    )
    assert found["Partition"]["Selected Parts"] == 4, found
    assert found["doc_key_bloom"]["Selected Parts"] == 1, found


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


def _stream(ch_client: Any, shard: str) -> None:
    """`vectors` filled by a writer's batches of 20 versions each, at rising versions, and
    merged five batches a part. Each batch embeds chunks 2 and 3 of its last three versions
    in the next batch, so neighbouring parts' versions overlap by those."""
    ch_client.command(f"SYSTEM STOP MERGES {shard}.vectors")
    stage = f"{shard}.vectors_stage"
    ch_client.command(f"CREATE TABLE {stage} AS {shard}.vectors")
    for start in range(0, _BATCHES, _BATCHES_A_PART):
        for batch in range(start, start + _BATCHES_A_PART):
            first = 10_000 + batch * 100
            own = _rows(
                f"{first} + intDiv(number, 4)",
                "number % 4",
                80,
                where=f"NOT (v >= {first + 17} AND c >= 2)",
            )
            ch_client.command(f"INSERT INTO {stage} {own}")
            if batch:
                lagged = _rows(f"{first - 100 + 17} + intDiv(number, 2)", "2 + number % 2", 6)
                ch_client.command(f"INSERT INTO {stage} {lagged}")
        ch_client.command(f"OPTIMIZE TABLE {stage} FINAL")
        ch_client.command(f"ALTER TABLE {shard}.vectors ATTACH PARTITION ID '5' FROM {stage}")
        ch_client.command(f"TRUNCATE TABLE {stage}")
    ch_client.command(f"DROP TABLE {stage} SYNC")
    levels = ch_client.query(
        "SELECT level FROM system.parts WHERE database = {db:String} "
        "AND table = 'vectors' AND active",
        parameters={"db": shard},
    ).result_rows
    assert len(levels) == _BATCHES // _BATCHES_A_PART
    assert all(level >= 1 for (level,) in levels), levels  # each part a merge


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
