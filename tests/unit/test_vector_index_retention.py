"""The document vector index's rows expire with their chunks.

`loom.chunk_vectors` and its staging table carry each chunk's `created_at` and its
namespace's retention stamps, and take the TTL of `loom.chunks` without its tiering. The
build reads the same window (`retention_overrides.ttl_days`): it copies no chunk past its
expiry and counts the index rows a TTL merge left past it.

A defect these fail on: an index row that outlives its chunk, a namespace override, an
org default or a stamp applied to the chunks and not to their copies, a copy's window
under the Postgres authority that differs from its chunk's, a graph moved to the warm
volume, a window the build reads that differs from the TTL, an expiry term that wraps at
DateTime's ceiling, and a fill that copies a row due to expire on arrival.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.core import pg
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_index as repo
from server.memory.domain.vector_index import MEMORY_INDEX
from server.memory.store import vector_index as memory_repo
from server.storage import retention_overrides
from server.storage.retention_state import RETENTION
from tests.unit.clickhouse_local import CLICKHOUSE, VECTOR, KeptCH, ddl, run
from tests.unit.test_retention_overrides import _FakeSettings

ROOT = Path(__file__).resolve().parents[2]
TWINS = ("loom.chunk_vectors", "loom.chunk_vectors_staging")
OVERRIDE = {"org": "o", "namespace": "n", "retention_days": 7, "warm_days": 0}
STAMPED = {t: frozenset({RETENTION}) for t in ("loom.chunks", *TWINS)}

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")


def _alters(settings_obj: Any, **kwargs: Any) -> dict[str, str]:
    out = retention_overrides.compute_alters(settings_obj, **kwargs)
    return {target.table: sql for target, sql, _ in out}


def _clause(sql: str) -> str:
    return sql.split(" MODIFY TTL ", 1)[1]


@pytest.mark.parametrize(
    ("postgres", "kwargs"),
    [
        (False, {}),
        (False, {"namespace_overrides": [OVERRIDE]}),
        (False, {"namespace_overrides": [OVERRIDE], "org_defaults": {"o": 9}}),
        (False, {"namespace_overrides": [OVERRIDE], "stamps": STAMPED}),
        (True, {"namespace_overrides": [OVERRIDE]}),
    ],
    ids=["window", "override", "org-default", "stamps", "postgres"],
)
def test_the_copies_take_the_chunks_clause_without_its_tiering(
    monkeypatch: pytest.MonkeyPatch, postgres: bool, kwargs: dict[str, Any]
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    tiered = _alters(_FakeSettings(retention_chunks_days=30, tiering_chunks_warm_days=10), **kwargs)
    untiered = _alters(_FakeSettings(retention_chunks_days=30), **kwargs)
    assert "TO VOLUME" in tiered["loom.chunks"]
    for twin in TWINS:
        assert "TO VOLUME" not in tiered[twin]
        assert _clause(tiered[twin]) == _clause(untiered["loom.chunks"])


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
_INDEXED = (
    "INSERT INTO loom.chunk_vectors SELECT org, namespace, embedding_model, source_uri, "
    "chunk_idx, doc_version, agent, user_id, session_id, embedding, created_at, 0, 0, 0 "
    "FROM loom.chunks WHERE source_uri = {uri:String} "
    "SETTINGS materialize_skip_indexes_on_insert = 0"
)
_SCOPE = {"org": "o", "ns": "docs", "model": "m"}
_RANGE = {**_SCOPE, "dim": 3072, "after": "doc://a", "upto": "doc://z"}


def _local(path: Path, *tables: str) -> None:
    run(["SET enable_quantized_codec = 1", *(ddl(t) for t in tables)], "SELECT 1", path=path)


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

    expiring = repo._BUILD_READS[False, True]
    assert _n(tmp_path, expiring.missing, **_RANGE, days=7) == 2
    assert _n(tmp_path, repo.MISSING, **_RANGE) == 2  # the old one's row is there already
    run(["USE loom"], expiring.fill, {**_RANGE, "days": 7, "rows": 9}, path=tmp_path)
    (indexed,) = run(
        ["USE loom"], "SELECT groupArray(source_uri) AS uris FROM chunk_vectors", path=tmp_path
    )
    assert sorted(indexed["uris"]) == ["doc://fresh", "doc://kept", "doc://old"]
    assert _n(tmp_path, repo.LIVE_UNEXPIRED_CHUNKS, **_SCOPE, days=7) == 2
    assert _n(tmp_path, repo.LIVE_CHUNKS, **_SCOPE) == 3
    # DateTime arithmetic wraps past 2106: the terms widen it.
    assert _n(tmp_path, repo.LIVE_UNEXPIRED_CHUNKS, **_SCOPE, days=36_500) == 3

    # A TTL merge removed the old chunk, not yet its index row.
    run(
        ["USE loom", "DELETE FROM chunks WHERE source_uri = 'doc://old'"], "SELECT 1", path=tmp_path
    )
    span = {**_SCOPE, "after": "doc://a", "upto": "doc://z"}

    def counted(sql: str, **expiry: int) -> dict[str, int]:
        (row,) = run(["USE loom"], sql, {**span, **expiry}, path=tmp_path)
        return {k: int(v) for k, v in row.items()}

    expiring_counts = repo._COUNTS[False, True]
    within = counted(expiring_counts, days=7, grace=4 * 86400)
    assert within == {"n": 3, "keys": 3, "dead": 0, "expired": 0}
    past = counted(expiring_counts, days=7, grace=3600)
    assert past == {"n": 3, "keys": 3, "dead": 0, "expired": 1}
    assert counted(repo.COUNTS) == {"n": 3, "keys": 3, "dead": 1, "expired": 0}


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
    for store, after, upto in (
        (repo, "doc://", "doc://z"),
        (memory_repo, memory_repo._cursor(""), memory_upto),
    ):
        span = {**_SCOPE, "dim": 3072, "after": after, "upto": upto, **expiry}
        for staged in (False, True):
            reads = store._BUILD_READS[staged, True]
            run(["USE loom"], reads.missing, span, path=tmp_path)
            run(["USE loom"], reads.fill, {**span, "rows": 1}, path=tmp_path)
        for tail in (False, True):
            counted = run(["USE loom"], store._COUNTS[tail, True], span, path=tmp_path)
            assert [int(counted[0]["expired"])] == [0]


@needs_clickhouse
@pytest.mark.asyncio
async def test_on_the_index_table_the_chunks_clause_deletes_what_it_deletes_of_the_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The clause that names each namespace and the one that reads each row's stamps
    both apply to the index table's own columns, and a TTL merge removes the rows past
    them."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = KeptCH(tmp_path, "SET enable_quantized_codec = 1", ddl("chunks"), ddl("chunk_vectors"))
    for uri, age in (("doc://fresh", 1), ("doc://old", 10)):
        await ch.execute(_CHUNK, {"uri": uri, "age": age})
        await ch.execute(_INDEXED, {"uri": uri})

    async def merged() -> list[str]:
        await ch.execute("OPTIMIZE TABLE loom.chunk_vectors FINAL")
        left = await ch.query_all("SELECT source_uri FROM loom.chunk_vectors ORDER BY source_uri")
        return [r["source_uri"] for r in left]

    override = {"org": "o", "namespace": "docs", "retention_days": 7, "warm_days": 0}
    named = _alters(_FakeSettings(), namespace_overrides=[override])
    await ch.execute(retention_overrides.alter_statement(named["loom.chunk_vectors"]))
    assert await merged() == ["doc://fresh"]

    stamped = _alters(_FakeSettings(), namespace_overrides=[override], stamps=STAMPED)
    await ch.execute(retention_overrides.alter_statement(stamped["loom.chunk_vectors"]))
    await ch.execute(_INDEXED, {"uri": "doc://old"})
    assert await merged() == ["doc://fresh", "doc://old"]  # stamped with no retention
    await ch.execute(
        "ALTER TABLE loom.chunk_vectors UPDATE retention_days = 7 WHERE 1 "
        "SETTINGS mutations_sync = 2"
    )
    assert await merged() == ["doc://fresh"]
