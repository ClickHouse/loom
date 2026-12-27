"""The document vector index's rows expire with their chunks.

`loom.chunk_vectors` and its staging table carry each chunk's `created_at` and its
namespace's retention stamps, and take the TTL of `loom.chunks` without its tiering. The
build reads the same window (`retention_overrides.ttl_days`, through
`retention_stamp.index_ttl_days`): it copies no chunk past its expiry, nor does a
restore's fill, and it counts the index rows a TTL merge left past it.

A defect these fail on: an index row that outlives its chunk, a namespace override or an
org default applied to the chunks and not to their copies, a copy's window under the
Postgres authority that differs from its chunk's, a graph moved to the warm volume, a
window the build reads that differs from the TTL, a namespace read as having no window
when its org has one, an expiry term that wraps at DateTime's ceiling or at a
parameter's, a fill that copies a row due to expire on arrival, a `MATERIALIZE TTL` that
rewrites a part and its graph, a staging table whose TTL merges rewrite a part its build
gave a graph, and a part the swap moves in with no expiry for the index table's TTL merge.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import pg
from server.core.vectors.index import staging
from server.core.vectors.index.domain import UNEXPIRED_SQL
from server.erasure.store import retention_recalc
from server.identity.app import retention_stamp
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_index as repo
from server.memory.domain.vector_index import MEMORY_INDEX
from server.memory.store import vector_index as memory_repo
from server.storage import retention_overrides
from tests.unit.clickhouse_local import CLICKHOUSE, COPYING_CHUNKS, VECTOR, KeptCH, ddl, run
from tests.unit.test_retention_overrides import _FakeSettings

ROOT = Path(__file__).resolve().parents[2]
TWINS = ("loom.chunk_vectors", "loom.chunk_vectors_staging")
OVERRIDE = {"org": "o", "namespace": "n", "retention_days": 7, "warm_days": 0}

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")


def _alters(settings_obj: Any, **kwargs: Any) -> dict[str, str]:
    out = retention_overrides.compute_alters(settings_obj, **kwargs)
    return {target.table: sql for target, sql, _ in out}


def _clause(sql: str) -> str:
    return sql.split(" MODIFY TTL ", 1)[1]


def _deletes(sql: str) -> str:
    """The clause of a `MODIFY TTL` without its tiering part."""
    return _clause(sql).split(" TO VOLUME 'warm', ", 1)[-1]


def _planned() -> dict[str, frozenset[str]]:
    """The stamps the Postgres authority's clauses read once every backfill finished,
    with the warm volume on every table: the copies' clauses read none, as the memory
    index's do."""
    return {
        t.table: stamps
        for t in retention_overrides.TARGETS
        if (stamps := retention_overrides.stamp_targets(t.table, frozenset({t.table})))
    }


@pytest.mark.parametrize(
    ("postgres", "kwargs"),
    [
        (False, {}),
        (False, {"namespace_overrides": [OVERRIDE]}),
        (False, {"namespace_overrides": [OVERRIDE], "org_defaults": {"o": 9}}),
        (True, {"namespace_overrides": [OVERRIDE]}),
        (True, {"namespace_overrides": [OVERRIDE], "stamps": _planned}),
    ],
    ids=["window", "override", "org-default", "postgres", "postgres-stamps"],
)
def test_the_copies_take_the_chunks_clause_without_its_tiering(
    monkeypatch: pytest.MonkeyPatch, postgres: bool, kwargs: dict[str, Any]
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    if "stamps" in kwargs:
        stamps = kwargs["stamps"]()
        assert "loom.chunks" in stamps and not set(TWINS) & set(stamps)
        kwargs = {**kwargs, "stamps": stamps}
    alters = _alters(_FakeSettings(retention_chunks_days=30, tiering_chunks_warm_days=10), **kwargs)
    assert "TO VOLUME" in alters["loom.chunks"]
    for twin in TWINS:
        assert "TO VOLUME" not in alters[twin]
        assert _clause(alters[twin]) == _deletes(alters["loom.chunks"])


def test_no_chunk_window_puts_no_ttl_on_the_copies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    alters = _alters(_FakeSettings(tiering_chunks_warm_days=10), namespace_overrides=[OVERRIDE])
    assert not set(TWINS) & set(alters)


@pytest.mark.parametrize(
    ("table", "postgres", "window", "own_or_org", "days"),
    [
        ("loom.chunk_vectors", False, 0, 0, 0),  # no window anywhere: never
        ("loom.chunk_vectors", False, 30, 0, 30),  # the deployment's window
        ("loom.chunk_vectors", False, 30, 7, 7),  # the namespace's, else its org's, first
        ("loom.chunk_vectors", False, 0, 7, 7),
        ("loom.chunk_vectors", True, 30, 7, 30),  # under Postgres, the deployment's alone
        ("loom.chunk_vectors", True, 0, 7, 0),
        ("loom.memory_vectors", False, 30, 7, 7),
        ("loom.memory_vectors", True, 30, 7, 0),  # Postgres holds memory: no TTL at all
    ],
)
def test_the_build_reads_the_window_the_ttl_applies(
    monkeypatch: pytest.MonkeyPatch,
    table: str,
    postgres: bool,
    window: int,
    own_or_org: int,
    days: int,
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    fake = _FakeSettings(retention_chunks_days=window, retention_memory_embeddings_days=window)
    assert retention_overrides.ttl_days(table, fake, own_or_org) == days
    overrides = [{**OVERRIDE, "retention_days": own_or_org}] if own_or_org else []
    alters = _alters(fake, namespace_overrides=overrides)
    assert (table in alters) == bool(days)
    if days:
        assert f"created_at + INTERVAL {days} DAY" in alters[table]


@pytest.mark.parametrize(
    ("own", "org", "days"), [(7, 9, 7), (0, 9, 9), (0, 0, 30)], ids=["own", "org", "neither"]
)
async def test_the_build_reads_each_namespaces_own_window_else_its_orgs(
    monkeypatch: pytest.MonkeyPatch, own: int, org: int, days: int
) -> None:
    """Each namespace's rows expire after its own retention, else its org's default, else
    the deployment's window, read from the stamps writers use, in one read."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(retention_stamp, "settings", _FakeSettings(retention_chunks_days=30))
    reads: list[set[tuple[str, str]]] = []

    async def stamps(keys: set[tuple[str, str]], **_: Any) -> dict[Any, retention_stamp.Stamp]:
        reads.append(keys)
        return {key: retention_stamp.Stamp(own, org, 0, 0.0) for key in keys}

    monkeypatch.setattr(retention_stamp, "stamps", stamps)
    scopes = {("o", "a"), ("o", "b")}

    found = await retention_stamp.index_ttl_days("loom.chunk_vectors", scopes)

    assert found == dict.fromkeys(scopes, days) and reads == [scopes]


@pytest.mark.parametrize(
    ("table", "days"), [("loom.chunk_vectors", 30), ("loom.memory_vectors", 0)]
)
async def test_under_the_postgres_authority_the_build_reads_no_stamp(
    monkeypatch: pytest.MonkeyPatch, table: str, days: int
) -> None:
    """Under the Postgres authority no namespace's window reaches an index table, so no
    stamp is read: the chunks' copies keep the deployment's window, and the memory
    copies, whose rows Postgres holds, none."""
    monkeypatch.setattr(pg, "enabled", lambda: True)
    windows = _FakeSettings(retention_chunks_days=30, retention_memory_embeddings_days=30)
    monkeypatch.setattr(retention_stamp, "settings", windows)

    async def stamps(keys: set[tuple[str, str]], **_: Any) -> dict[Any, retention_stamp.Stamp]:
        raise AssertionError("no stamp changes the window of this table")

    monkeypatch.setattr(retention_stamp, "stamps", stamps)

    assert await retention_stamp.index_ttl_days(table, {("o", "a")}) == {("o", "a"): days}


def test_the_build_names_the_migration_from_which_rows_carry_their_chunks_time() -> None:
    (path,) = (ROOT / "schemas" / "migrations").glob(f"{DOCUMENT_INDEX.stamped_migration}_*.sql")
    text = path.read_text()
    for table in TWINS:
        assert f"ALTER TABLE {table}\n    ADD COLUMN IF NOT EXISTS created_at DateTime" in text
    # The memory index's rows carried their search document's time from the start.
    assert MEMORY_INDEX.stamped_migration == 0


# A chunk of namespace `docs` that is `age` days old, and its index row.
_CHUNK = (
    "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, embedding_model, "
    "embedding_dim, embedding, doc_version, agent, user_id, session_id, created_at) "
    "SELECT 'o', 'docs', {uri:String}, 0, 'text', 'm', 3072, "
    f"{VECTOR}, 1, 'a1', 'u1', 's1', now() - toIntervalDay({{age:UInt16}})"
)


def _copy(table: str) -> str:
    return (
        f"INSERT INTO loom.{table} SELECT org, namespace, embedding_model, source_uri, "
        "chunk_idx, doc_version, agent, user_id, session_id, embedding, created_at, 0, 0, 0 "
        "FROM loom.chunks "
    )


def _graphed(table: str) -> str:
    """Every chunk's row in `table`, in one part that holds its graph."""
    return f"{_copy(table)}SETTINGS materialize_skip_indexes_on_insert = 1"


def _part(table: str) -> str:
    """The active part of `table`: its rows and its graph's bytes."""
    return (
        "SELECT name, partition_id, rows, secondary_indices_uncompressed_bytes AS graph "
        f"FROM system.parts WHERE database = 'loom' AND table = '{table}' AND active"
    )


_INDEXED = (
    f"{_copy('chunk_vectors')}WHERE source_uri = {{uri:String}} "
    "SETTINGS materialize_skip_indexes_on_insert = 0"
)
_GRAPHED = _graphed("chunk_vectors")
_PART = _part("chunk_vectors")
_SCOPE = {"org": "o", "ns": "docs", "model": "m"}
_RANGE = {**_SCOPE, "dim": 3072, "after": "doc://a", "upto": "doc://z"}


def _local(path: Path, *tables: str) -> None:
    """The tables kept under `path`. With the chunks it keeps their copy, which the view
    fills as each chunk is inserted: an index fill takes its vectors from the copy."""
    copy = [ddl("chunk_ivf"), COPYING_CHUNKS] if "chunks" in tables else []
    setup = ["SET enable_quantized_codec = 1", *(ddl(t) for t in tables), *copy]
    run(setup, "SELECT 1", path=path)


def _n(path: Path, sql: str, **params: Any) -> int:
    (row,) = run(["USE loom"], sql, params, path=path)
    return int(row["n"])


@needs_clickhouse
def test_the_build_copies_no_chunk_past_its_expiry_and_counts_the_rows_left(
    tmp_path: Path,
) -> None:
    """A chunk 10 days old in a namespace whose rows expire after 7 is past it: the fill
    copies none, and the live count leaves it out. Its index row, written before it
    expired, is no dead row once a TTL merge removed the chunk; it is an expired one
    once it is past the TTL merge period too. A window of 36,500 days keeps a fresh row
    unexpired."""
    _local(tmp_path, "chunks", "chunk_supersessions", "chunk_vectors")
    for uri, age in (("doc://fresh", 1), ("doc://old", 10), ("doc://kept", 3)):
        run(["USE loom"], _CHUNK, {"uri": uri, "age": age}, path=tmp_path)
    run(["USE loom"], _INDEXED, {"uri": "doc://old"}, path=tmp_path)

    expiring = repo.WALK_READS.of(DOCUMENT_INDEX.index_table, 7)
    assert _n(tmp_path, expiring.missing, **_RANGE, days=7) == 2
    assert (
        _n(tmp_path, repo.WALK_READS.of(DOCUMENT_INDEX.index_table).missing, **_RANGE) == 2
    )  # the old one's row is there already
    run(["USE loom"], expiring.fill, {**_RANGE, "days": 7, "rows": 9}, path=tmp_path)
    (indexed,) = run(
        ["USE loom"], "SELECT groupArray(source_uri) AS uris FROM chunk_vectors", path=tmp_path
    )
    assert sorted(indexed["uris"]) == ["doc://fresh", "doc://kept", "doc://old"]
    assert _n(tmp_path, repo.LIVE_UNEXPIRED_CHUNKS, **_SCOPE, days=7) == 2
    assert _n(tmp_path, repo.LIVE_CHUNKS, **_SCOPE) == 3
    # DateTime arithmetic wraps past 2106: the terms widen it.
    assert _n(tmp_path, repo.LIVE_UNEXPIRED_CHUNKS, **_SCOPE, days=36_500) == 3
    # A deployment's window has no upper bound, and a UInt16 parameter would wrap 70,000
    # days to 4,464: a row 5,000 days old would read as expired.
    aged = "SELECT now() - toIntervalDay(5000) AS created_at"
    (row,) = run([], f"SELECT {UNEXPIRED_SQL} AS kept FROM ({aged})", {"days": 70_000})
    assert int(row["kept"]) == 1

    # A TTL merge removed the old chunk, not yet its index row.
    run(
        ["USE loom", "DELETE FROM chunks WHERE source_uri = 'doc://old'"], "SELECT 1", path=tmp_path
    )
    span = {**_SCOPE, "after": "doc://a", "upto": "doc://z"}

    def counted(sql: str, **expiry: int) -> dict[str, int]:
        (row,) = run(["USE loom"], sql, {**span, **expiry}, path=tmp_path)
        return {k: int(v) for k, v in row.items()}

    expiring_counts = repo.COUNTS[DOCUMENT_INDEX.index_table, False, True]
    within = counted(expiring_counts, days=7, grace=4 * 86400)
    assert within == {"n": 3, "keys": 3, "dead": 0, "expired": 0}
    past = counted(expiring_counts, days=7, grace=3600)
    assert past == {"n": 3, "keys": 3, "dead": 0, "expired": 1}
    assert counted(repo.COUNTS[DOCUMENT_INDEX.index_table, False, False]) == {
        "n": 3,
        "keys": 3,
        "dead": 1,
        "expired": 0,
    }


@needs_clickhouse
def test_every_statement_of_a_namespace_whose_rows_expire_runs_on_the_tables(
    tmp_path: Path,
) -> None:
    """Each plane's statements with the expiry terms bind their parameters and resolve
    their columns on the tables as schema.sql has them."""
    _local(
        tmp_path,
        "chunks",
        "chunk_supersessions",
        "chunk_vectors",
        "chunk_vectors_staging",
        "memory_embeddings",
        "memory_vectors",
        "memory_vectors_staging",
    )
    expiry = {"days": 7, "grace": 3600}
    memory_upto = ("~", "", "", "", "")
    tails = (False, True)
    # A memory build unit is one scope of a namespace.
    for spec, walks, counts, after, upto, unit in (
        (
            DOCUMENT_INDEX,
            repo.WALK_READS,
            [repo.COUNTS[DOCUMENT_INDEX.index_table, tail, True] for tail in tails],
            "doc://",
            "doc://z",
            {},
        ),
        (
            MEMORY_INDEX,
            memory_repo._WALK_READS,
            [memory_repo._COUNTS[tail, True] for tail in tails],
            memory_repo.parse_cursor(""),
            memory_upto,
            {"scope": "private"},
        ),
    ):
        span = {**_SCOPE, **unit, "dim": 3072, "after": after, "upto": upto, **expiry}
        for table in (spec.index_table, spec.staging_table):
            reads = walks.of(table, 7)
            run(["USE loom"], reads.missing, span, path=tmp_path)
            run(["USE loom"], reads.fill, {**span, "rows": 1}, path=tmp_path)
        for sql in counts:
            counted = run(["USE loom"], sql, span, path=tmp_path)
            assert [int(counted[0]["expired"])] == [0]


@needs_clickhouse
def test_a_restore_fills_no_index_row_of_a_chunk_past_its_expiry(tmp_path: Path) -> None:
    """A restore's fill in a namespace whose rows expire copies the restored chunks not
    past their expiry, and without a window every one."""
    _local(tmp_path, "chunks", "chunk_vectors")
    for uri, age in (("doc://fresh", 1), ("doc://old", 10)):
        run(["USE loom"], _CHUNK, {"uri": uri, "age": age}, path=tmp_path)
    restored = {**_SCOPE, "dim": 3072, "vs": [1]}
    uris = "SELECT arraySort(groupArray(source_uri)) AS uris FROM chunk_vectors"

    for uri in ("doc://fresh", "doc://old"):
        fill = {**restored, "uri": uri, "days": 7}
        run(
            ["USE loom"],
            repo.COPIES[DOCUMENT_INDEX.index_table].fill_versions_unexpired,
            fill,
            path=tmp_path,
        )
    assert run(["USE loom"], uris, path=tmp_path) == [{"uris": ["doc://fresh"]}]
    run(
        ["USE loom"],
        repo.COPIES[DOCUMENT_INDEX.index_table].fill_versions,
        {**restored, "uri": "doc://old"},
        path=tmp_path,
    )
    assert run(["USE loom"], uris, path=tmp_path) == [{"uris": ["doc://fresh", "doc://old"]}]


def test_every_index_table_recalculates_its_ttl_and_only_a_staging_table_drops_parts() -> None:
    """The schema gives every index table and staging table
    `materialize_ttl_recalculate_only`, so a `MATERIALIZE TTL` records each part's expiry
    and rewrites no part, and only the staging tables `ttl_only_drop_parts`: their merges
    leave the graph out, and the index tables' TTL merges rewrite a part with its graph."""
    for spec in (DOCUMENT_INDEX, MEMORY_INDEX):
        index, staged = (
            ddl(t.removeprefix("loom.")) for t in (spec.index_table, spec.staging_table)
        )
        assert all("materialize_ttl_recalculate_only = 1" in t for t in (index, staged))
        assert "ttl_only_drop_parts = 1" in staged and "ttl_only_drop_parts" not in index


@needs_clickhouse
def test_a_staging_tables_ttl_merge_leaves_a_built_part_that_holds_a_row_to_keep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A staged part that holds its graph and one row past its expiry under the chunks'
    clause: the staging table's TTL drops only a part whose every row expired, so the
    merge choice its background makes picks no TTL merge of the part, and its rows and
    graph stay as they are. A copy of the table without `ttl_only_drop_parts`, given the
    same rows, has its part written anew by a TTL merge, without the row and without the
    graph, which a staging table's merges leave out."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    staged, control = "chunk_vectors_staging", "chunk_vectors_staging_control"
    override = {"org": "o", "namespace": "docs", "retention_days": 7, "warm_days": 0}
    clause = retention_overrides.alter_statement(
        _alters(_FakeSettings(), namespace_overrides=[override])[f"loom.{staged}"]
    )
    # No TTL merge runs until both parts are built and read.
    held = "max_number_of_merges_with_ttl_in_pool"
    setup = [
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl(staged),
        f"CREATE TABLE loom.{control} AS loom.{staged}",
        f"ALTER TABLE loom.{control} MODIFY SETTING ttl_only_drop_parts = 0",
        *(f"ALTER TABLE loom.{t} MODIFY SETTING {held} = 0" for t in (staged, control)),
        clause,
        clause.replace(f"loom.{staged} ", f"loom.{control} ", 1),
    ]
    run(setup, "SELECT 1", path=tmp_path)
    for uri, age in (("doc://fresh", 1), ("doc://old", 10)):
        run(["USE loom"], _CHUNK, {"uri": uri, "age": age}, path=tmp_path)
    parts = (
        "SELECT table, name, rows, secondary_indices_uncompressed_bytes AS graph "
        f"FROM system.parts WHERE database = 'loom' AND table IN ('{staged}', '{control}') "
        "AND active ORDER BY table"
    )
    built = run(["USE loom", _graphed(staged), _graphed(control)], parts, path=tmp_path)
    assert [(int(p["rows"]), int(p["graph"]) > 0) for p in built] == [(2, True), (2, True)]

    # An OPTIMIZE without FINAL runs the merge choice the background runs, TTL merges
    # included once the pool takes them, and the merge it picks before it returns.
    chosen = run(
        [
            *(f"ALTER TABLE loom.{t} RESET SETTING {held}" for t in (staged, control)),
            *(f"OPTIMIZE TABLE loom.{t}" for t in (staged, control)),
        ],
        parts,
        path=tmp_path,
    )
    assert (int(chosen[1]["rows"]), int(chosen[1]["graph"])) == (1, 0)
    assert chosen[0] == built[0]


@needs_clickhouse
def test_a_part_the_swap_moves_in_keeps_its_expiry_for_the_index_tables_ttl_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The build's swap (`staging.replace_sql`) moves a staged part in with the expiry
    its staging table's TTL recorded as it was written: the index table's merge choice
    picks a TTL merge of the part, which removes the row past its expiry and builds the
    merged part's graph. A part moved from a table with no TTL records no expiry, so no
    TTL merge is picked for it and its expired row stays."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    index, staged = (t.removeprefix("loom.") for t in TWINS)
    bare, control = "chunk_vectors_bare", "chunk_vectors_control"
    override = {"org": "o", "namespace": "docs", "retention_days": 7, "warm_days": 0}
    named = _alters(_FakeSettings(), namespace_overrides=[override])
    clauses = [retention_overrides.alter_statement(named[t]) for t in TWINS]
    # No TTL merge runs until both parts are moved in and read.
    held = "max_number_of_merges_with_ttl_in_pool"
    setup = [
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl(index),
        ddl(staged),
        # Copies taken before the clauses: a staging table with no TTL, and an index
        # table that takes the clause too.
        f"CREATE TABLE loom.{bare} AS loom.{staged}",
        f"CREATE TABLE loom.{control} AS loom.{index}",
        *(f"ALTER TABLE loom.{t} MODIFY SETTING {held} = 0" for t in (index, control)),
        *clauses,
        clauses[0].replace(f"loom.{index} ", f"loom.{control} ", 1),
    ]
    run(setup, "SELECT 1", path=tmp_path)
    for uri, age in (("doc://fresh", 1), ("doc://old", 10)):
        run(["USE loom"], _CHUNK, {"uri": uri, "age": age}, path=tmp_path)
    (built,) = run(["USE loom", _graphed(staged), _graphed(bare)], _part(staged), path=tmp_path)
    swaps = [
        staging.replace_sql(DOCUMENT_INDEX, DOCUMENT_INDEX.index_table),
        f"ALTER TABLE loom.{control} REPLACE PARTITION ID {{pid:String}} FROM loom.{bare}",
    ]
    moved = run(["USE loom", *swaps], _part(index), {"pid": built["partition_id"]}, path=tmp_path)
    assert [(int(p["rows"]), int(p["graph"]) > 0) for p in moved] == [(2, True)]

    # An OPTIMIZE without FINAL runs the merge choice the background runs, TTL merges
    # included once the pool takes them, and the merge it picks before it returns.
    merges = [
        *(f"ALTER TABLE loom.{t} RESET SETTING {held}" for t in (index, control)),
        *(f"OPTIMIZE TABLE loom.{t}" for t in (index, control)),
    ]
    (merged,) = run(["USE loom", *merges], _part(index), path=tmp_path)
    assert int(merged["rows"]) == 1 and int(merged["graph"]) > 0
    left = "SELECT arraySort(groupArray(source_uri)) AS uris FROM loom.{}"
    assert run([], left.format(index), path=tmp_path) == [{"uris": ["doc://fresh"]}]
    kept = [{"uris": ["doc://fresh", "doc://old"]}]
    assert run([], left.format(control), path=tmp_path) == kept


@needs_clickhouse
@pytest.mark.asyncio
async def test_on_the_index_table_the_chunks_clause_leaves_rows_and_graphs_to_the_ttl_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The clause that names each namespace applies to the index table's own columns.
    The retention recalculation's `MATERIALIZE TTL` records each part's expiry and
    rewrites no part: the row past it stays, and the part keeps the graph it was built
    with, which the candidate read uses. The TTL merge removes the row and builds the
    merged part's graph."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = KeptCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        ddl("chunk_vectors"),
        # No TTL merge runs in the background between the statements: the test merges.
        "ALTER TABLE loom.chunk_vectors MODIFY SETTING max_number_of_merges_with_ttl_in_pool = 0",
    )
    for uri, age in (("doc://fresh", 1), ("doc://old", 10)):
        await ch.execute(_CHUNK, {"uri": uri, "age": age})
    await ch.execute(_GRAPHED)
    override = {"org": "o", "namespace": "docs", "retention_days": 7, "warm_days": 0}
    named = _alters(_FakeSettings(), namespace_overrides=[override])
    await ch.execute(retention_overrides.alter_statement(named["loom.chunk_vectors"]))

    (built,) = await ch.query_all(_PART)
    table, pid, since = "loom.chunk_vectors", built["partition_id"], datetime(2000, 1, 1)
    assert not await retention_recalc.check_or_submit_recalculation(table, pid, since=since, ch=ch)
    assert await retention_recalc.check_or_submit_recalculation(table, pid, since=since, ch=ch)
    (recalculated,) = await ch.query_all(_PART)
    assert recalculated["name"] != built["name"]  # the mutation wrote the part's expiry
    assert int(recalculated["rows"]) == 2 and int(built["graph"]) > 0
    assert recalculated["graph"] == built["graph"]
    scope = {"org": "o", "idx": ["docs"], "model": "m", "c": 10, "q": [0.1] * 3072}
    plan = await ch.query_all(
        f"EXPLAIN indexes = 1 {repo.CANDIDATES[DOCUMENT_INDEX.index_table]}", scope
    )
    assert any(row["explain"].endswith("Name: embedding_hnsw") for row in plan)

    await ch.execute("OPTIMIZE TABLE loom.chunk_vectors FINAL")
    left = await ch.query_all("SELECT source_uri FROM loom.chunk_vectors")
    assert [r["source_uri"] for r in left] == ["doc://fresh"]
    (merged,) = await ch.query_all(_PART)
    assert int(merged["rows"]) == 1 and int(merged["graph"]) > 0
