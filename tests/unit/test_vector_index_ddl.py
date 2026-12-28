"""The vector index of loom.chunk_vectors, and of each later document graph table, is
rendered for the width a deployment stores.

A defect these fail on: an index left at the migration's 3,072 on a deployment that
stores another width (ClickHouse then refuses every insert), a graph table the runner
does not render, a quantization that follows neither the width nor its class's
setting, a runner that edits the migration file (its checksum is recorded),
or a flag sent with the statement that no supported ClickHouse needs. CH-free.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.hashing import sha256_text
from server.core.schema import migrate
from server.core.schema import vector_index_ddl as vid
from server.core.schema.journal import split_statements
from server.core.schema.vector_codec_ddl import CODED_TABLES
from server.core.vectors.index.classes import VectorClass

MIGRATIONS = Path(__file__).resolve().parents[2] / "schemas" / "migrations"


def _migration() -> Path:
    """The migration that creates `loom.chunk_vectors`: `NNN_chunk_vectors.sql`, not the
    memory chunk index's `NNN_memory_chunk_vectors.sql`."""
    (path,) = MIGRATIONS.glob("[0-9][0-9][0-9]_chunk_vectors.sql")
    return path


def _create() -> str:
    (stmt,) = split_statements(_migration().read_text())
    return stmt


class _Recorder:
    """Records each statement sent; `declared` is the index each table holds already."""

    def __init__(self, declared: dict[str, str] | None = None) -> None:
        self.sent: list[tuple[str, dict[str, int] | None]] = []
        self.declared = declared or {}

    def command(self, sql: str, settings: dict[str, int] | None = None) -> None:
        self.sent.append((sql, settings))

    def query(self, sql: str, parameters: dict[str, Any]) -> SimpleNamespace:
        assert sql == vid.DECLARED_TABLES and parameters["name"] == vid.INDEX_NAME
        held = [(t, ty) for t, ty in self.declared.items() if t in parameters["tables"]]
        return SimpleNamespace(result_rows=held)


def _applied(**kw: Any) -> tuple[str, dict[str, int] | None]:
    ch = _Recorder()
    migrate._apply_file(ch, _migration(), dry=False, **kw)  # type: ignore[arg-type]
    ((sql, settings),) = ch.sent
    return sql, settings


def _declared(sql: str) -> str:
    (clause,) = re.findall(r"vector_similarity\([^)]*\)", sql)
    return clause


def test_the_migration_declares_the_index_the_module_renders() -> None:
    """The file is written for a 3,072-wide vector: the module renders the same text."""
    assert _declared(_create()) == vid.index_type(3072)
    assert vid.rewrite_statement(_create(), 3072, {}) == _create()
    assert f"GRANULARITY {vid.GRANULARITY}" in _create()
    assert not set(vid.INDEX_TABLES) & set(CODED_TABLES)  # the codec rewrite leaves them alone


@pytest.mark.parametrize("width", [256, 1024, 1536, 3072, 4096])
def test_the_index_takes_the_stored_width(width: int) -> None:
    """A coded deployment's index takes the width of its codec."""
    sql, _ = _applied(coded=True, codec_dim=width)
    assert _declared(sql) == vid.index_type(width)
    assert f"'cosineDistance', {width}," in sql
    # nothing but the dimension and the quantization changed
    assert vid.rewrite_statement(sql, 3072, {}) == _create()


def test_each_staging_table_takes_the_stored_width() -> None:
    """A build moves a staging partition into its index table with `REPLACE PARTITION`,
    which ClickHouse refuses unless both tables declare the same index: the runner
    renders each staging table's index at the deployment's width and its quantization,
    as it renders the index table's."""
    (path,) = MIGRATIONS.glob("*_vector_staging_tables.sql")
    creates = split_statements(path.read_text())
    assert len(creates) == 2 and all(vid.declares_index(stmt) for stmt in creates)
    for stmt in creates:
        assert _declared(vid.rewrite_statement(stmt, 1024, {})) == vid.index_type(1024)
    ch = _Recorder()
    migrate._apply_file(ch, path, dry=False, coded=True, codec_dim=1024)  # type: ignore[arg-type]
    sent = [sql for sql, _ in ch.sent]
    assert [_declared(sql) for sql in sent] == [vid.index_type(1024)] * 2
    assert all("'cosineDistance', 1024, 'i8'," in sql for sql in sent)


def test_a_plain_deployment_takes_the_configured_width(monkeypatch: pytest.MonkeyPatch) -> None:
    """With plain vector tables the runner resolves no codec width: the index takes
    LOOM_EMBEDDING_DIM, the width such a deployment's vectors have."""
    from server.settings import settings

    monkeypatch.setattr(settings, "embedding_dim", 768)
    sql, _ = _applied()
    assert _declared(sql) == vid.index_type(768)


@pytest.mark.parametrize("width", [768, 1536])
def test_every_later_graph_table_takes_the_stored_width(width: int) -> None:
    """The migration that creates the other document graph tables writes each one's
    index for a 3,072-wide vector, as the first table's: the runner renders every one of
    them for the width the deployment stores, since `INDEX_TABLES` names each."""
    (path,) = MIGRATIONS.glob("*_chunk_vector_tables.sql")
    ch = _Recorder()
    migrate._apply_file(ch, path, dry=False, coded=True, codec_dim=width)  # type: ignore[arg-type]
    created = {re.findall(r"loom\.(\w+)", sql)[0]: sql for sql, _ in ch.sent}
    assert set(created) == {"chunk_vectors_2", "chunk_vectors_3", "chunk_vectors_4"}
    for table, sql in created.items():
        assert table in vid.INDEX_TABLES and _declared(sql) == vid.index_type(width), table
        assert vid.rewrite_statement(sql, 3072, {}) in split_statements(path.read_text())


def test_the_quantization_follows_the_width_table() -> None:
    assert vid.QUANTIZATION_BY_WIDTH == ((3072, "b1"), (1, "i8"))
    assert [vid.width_quantization(w) for w in (1, 384, 1024, 3071)] == ["i8"] * 4
    assert [vid.width_quantization(w) for w in (3072, 4096, 65528)] == ["b1"] * 3
    # ClickHouse refuses `b1` over a width that is not a multiple of 8
    assert [vid.width_quantization(w) for w in (3073, 4100, 65535)] == ["i8"] * 3
    for bad in (0, -8, 65536, True, 3072.0, "3072"):
        with pytest.raises(ValueError, match="dimensions"):
            vid.width_quantization(bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="dimensions"):
            vid.quantization(bad, "documents")  # type: ignore[arg-type]


def test_every_index_table_has_a_class_with_a_quantization_setting() -> None:
    """Each index table's class decides its quantization; a graph table and its staging
    table share one, since `REPLACE PARTITION` needs both to declare the same index."""
    from server.settings import Settings

    for table in vid.INDEX_TABLES:
        cls = vid.table_class(table)
        assert f"vector_hnsw_quantization_{cls}" in Settings.model_fields, table
        if f"{table}_staging" in vid.INDEX_TABLES:
            assert vid.table_class(f"{table}_staging") == cls
    assert vid.class_tables("memory") == (
        "memory_vectors",
        "memory_vectors_staging",
        "memory_chunk_vectors",
        "memory_chunk_vectors_staging",
    )


def test_a_class_quantization_is_declared_for_its_tables_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A class that names its quantization has its tables declared at it, by the
    migration runner and by the embedding rebuild; the other classes keep the width's.
    `b1` on a width that is not a multiple of 8 takes the width's, as ClickHouse refuses
    it."""
    from server.settings import settings

    monkeypatch.setattr(settings, "vector_hnsw_quantization_documents", "i8")
    assert vid.quantization(3072, "documents") == "i8"
    assert vid.quantization(3072, "memory") == "b1"
    assert _declared(vid.rewrite_statement(_create(), 3072, {})) == vid.index_type(3072, "i8")
    sql, _ = _applied(coded=True, codec_dim=3072)
    assert "'cosineDistance', 3072, 'i8'," in sql
    _, add = vid.redeclare_statements("chunk_vectors_2", 3072)
    assert vid.index_type(3072, "i8") in add
    _, add = vid.redeclare_statements("memory_vectors", 3072)
    assert vid.index_type(3072, "b1") in add
    monkeypatch.setattr(settings, "vector_hnsw_quantization_code", "b1")
    assert vid.quantization(1024, "code") == "b1"
    assert vid.quantization(1020, "code") == "i8"


@pytest.mark.parametrize(
    ("cls", "name"),
    [
        ("conversations", "vector_hnsw_quantization_conversations"),
        ("entities", "vector_hnsw_quantization_entities"),
        ("tracker", "vector_hnsw_quantization_tracker"),
        ("other", "vector_hnsw_quantization_other"),
    ],
)
def test_a_class_quantization_setting_reaches_every_table_of_its_class(
    monkeypatch: pytest.MonkeyPatch, cls: VectorClass, name: str
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, name, "b1")
    tables = vid.class_tables(cls)
    assert tables
    for table in vid.INDEX_TABLES:
        _, add = vid.redeclare_statements(table, 1024)
        assert vid.index_type(1024, "b1" if table in tables else "i8") in add, table


def test_a_new_table_takes_the_quantization_its_class_declares_already(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The setting is read where every table of a class is declared: a graph table
    created later, under a setting changed since, takes the quantization its class's
    tables declare, or its graph and the shared staging table would differ and
    `REPLACE PARTITION` would refuse the build. With none declared, the class's first
    table takes the setting; another class's index does not count."""
    from server.settings import settings

    monkeypatch.setattr(settings, "vector_hnsw_quantization_documents", "b1")
    (path,) = MIGRATIONS.glob("*_chunk_vector_tables.sql")
    held = {"chunk_vectors": vid.index_type(1024, "i8"), "memory_vectors": vid.index_type(1024)}
    ch = _Recorder(held)
    migrate._apply_file(ch, path, dry=False, coded=True, codec_dim=1024)  # type: ignore[arg-type]
    assert [_declared(sql) for sql, _ in ch.sent] == [vid.index_type(1024, "i8")] * 3
    ch = _Recorder({"memory_vectors": vid.index_type(1024, "i8")})
    migrate._apply_file(ch, path, dry=False, coded=True, codec_dim=1024)  # type: ignore[arg-type]
    assert [_declared(sql) for sql, _ in ch.sent] == [vid.index_type(1024, "b1")] * 3
    # a declared `b1` the new width cannot take leaves the width's
    stmt = split_statements(path.read_text())[0]
    assert _declared(
        vid.rewrite_statement(stmt, 1020, held | {"chunk_vectors": vid.index_type(1024, "b1")})
    ) == vid.index_type(1020, "i8")


def test_the_declared_quantization_is_read_from_the_type() -> None:
    assert vid.declared_quantization(vid.index_type(1024, "b1")) == "b1"
    assert vid.declared_quantization(f"  {vid.index_type(64)}") == "i8"
    assert vid.declared_quantization("minmax") == ""


def test_a_named_quantization_replaces_the_widths_alone() -> None:
    """The loaded-bytes bench measures a width at another quantization than the one the
    width takes; the rest of the expression is the tables'."""
    assert vid.index_type(64, "b1") == vid.index_type(64).replace("'i8'", "'b1'")
    assert vid.index_type(3072, "") == vid.index_type(3072)


def test_the_migration_file_is_not_rewritten_on_disk() -> None:
    """The ledger records the file's checksum: rendering changes the statement sent,
    never the file."""
    before = sha256_text(_migration().read_text())
    sql, _ = _applied(coded=True, codec_dim=1024)
    assert sql != _create()
    assert sha256_text(_migration().read_text()) == before
    assert "3072, 'b1'" in _migration().read_text()


def test_the_statement_is_sent_with_no_setting() -> None:
    """ClickHouse 26.4 and later create the index with no flag, so none is sent: a
    server that holds a setting read-only refuses a statement that carries it."""
    _, settings = _applied(coded=True, codec_dim=3072)
    assert not settings


def test_only_the_index_tables_create_is_rewritten() -> None:
    other = _create().replace("loom.chunk_vectors", "loom.other_vectors")
    assert not vid.declares_index(other)
    assert vid.rewrite_statement(other, 8, {}) == other
    alter = "ALTER TABLE loom.chunk_vectors ADD COLUMN IF NOT EXISTS x UInt8"
    assert vid.rewrite_statement(alter, 8, {}) == alter


def test_the_index_is_declared_again_by_two_idempotent_statements() -> None:
    drop, add = vid.redeclare_statements("chunk_vectors", 1024)
    assert drop == "ALTER TABLE loom.chunk_vectors DROP INDEX IF EXISTS embedding_hnsw"
    assert add == (
        "ALTER TABLE loom.chunk_vectors ADD INDEX IF NOT EXISTS embedding_hnsw embedding "
        "TYPE vector_similarity('hnsw', 'cosineDistance', 1024, 'i8', 32, 128) "
        "GRANULARITY 100000000"
    )
    # the line ClickHouse prints for it is the one the dump keeps
    assert vid.is_declared_index("chunk_vectors", "    INDEX " + add.split(" EXISTS ", 1)[1])
    assert not vid.is_declared_index("chunks", "    INDEX " + add.split(" EXISTS ", 1)[1])
    with pytest.raises(ValueError):
        vid.redeclare_statements("chunks", 1024)  # a table that holds no index
