"""`scripts/ops/vector_codec_rebuild.py --plain` moves `loom.chunks.embedding` off the
codec: the twin is plain, keeps the vectors of access mirrors and derived shadows alone,
is copied one partition a statement and hashed as it stores them, and the run refuses
until the migration ledger and every live server process say no build reads the chunks'
vectors.

A defect these fail on: a coded or differently declared twin, a twin that keeps a vector
the copy already holds or drops a mirror's or a shadow's, a gate that hashes the source's
vectors as they were rather than as the twin stores them, a recall gate over a twin with
no codes, a copy in one statement past the abort file, a partition id spliced in
unchecked, a patch part's partition copied as one of the table's, a run before the
migration or beside an older server process, and a rebuild of `chunks` back onto the
codec.
"""

from __future__ import annotations

from typing import Any

import pytest

from scripts.ops import vector_codec_rebuild as vcr
from server.core import instances
from server.core.schema import table_rebuild as tr
from server.knowledge.domain.vector_copy import VECTORS_IN_COPY_MIGRATION, keeps_vector_sql
from server.settings import settings as loom_settings
from tests.unit.clickhouse_local import CLICKHOUSE, run
from tests.unit.test_vector_codec_rebuild_tool import _CH, _R, DIM, _writes

CODED = f"""CREATE TABLE loom.chunks
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `embedding_dim` UInt16,
    `embedding` Array(BFloat16) CODEC(Quantized('rabitq', {DIM}, 0)),
    `created_at` DateTime
)
ENGINE = MergeTree
PARTITION BY toYYYYMM(created_at)
ORDER BY (org, namespace)
SETTINGS index_granularity = 8192"""
PLAIN = CODED.replace(f"CODEC(Quantized('rabitq', {DIM}, 0))", "CODEC(NONE)")
EMPTY = "CAST([] AS Array(BFloat16))"


class _Chunks(_CH):
    """The rebuild tool's fake with the `--plain` reads: the migration ledger and the live
    table's partitions; a copy statement per partition lands its share of the rows."""

    def __init__(self, **tables: dict[str, Any]) -> None:
        super().__init__(**tables)
        self.ledger = 1
        self.partitions = ["202502", "202501"]

    def _answer(self, sql: str, p: dict[str, Any]) -> _R:
        if sql == vcr.VECTORS_IN_COPY_RECORDED:
            return _R([(self.ledger,)])
        if sql == vcr.PARTITIONS_SQL:
            assert p == {"t": "chunks"}
            return _R([(part,) for part in self.partitions])
        return super()._answer(sql, p)

    def command(self, stmt: str, parameters: Any = None, settings: Any = None) -> None:
        super().command(stmt, parameters, settings)
        s = " ".join(stmt.split())
        if s.startswith("INSERT INTO") and "WHERE _partition_id = " in s:
            twin, source = s.split()[2].removeprefix("loom."), s.split("FROM loom.")[1].split()[0]
            self.t[twin]["rows"] = self.t[source]["rows"]


@pytest.fixture(autouse=True)
def _run_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setattr(loom_settings, "embedding_dim", DIM)
    monkeypatch.chdir(tmp_path)
    _fleet(monkeypatch, [])


def _fleet(monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]] | Exception) -> None:
    """The live server processes `instances.read_live` answers, or the error it raises."""

    async def read_live(ch: Any, **kw: Any) -> list[dict[str, Any]]:
        assert kw == {"all_deployments": True, "cache": False}
        if isinstance(rows, Exception):
            raise rows
        return rows

    monkeypatch.setattr(instances, "read_live", read_live)


def _run(ch: _CH, *flags: str) -> int:
    return vcr.main(
        ["--table", "chunks", "--columns", "embedding", "--plain", "--settle-s", "0", *flags],
        ch=ch,
    )


def _live(ddl: str = CODED) -> dict[str, Any]:
    return {"ddl": ddl, "rows": 5, "uuid": "live"}


def test_the_twin_declares_the_column_plain_as_a_fresh_install_does() -> None:
    twin = vcr.rewrite_ddl_plain(CODED, "loom.chunks", "loom.chunks_rebuild", ["embedding"])
    assert twin == PLAIN.replace("CREATE TABLE loom.chunks\n", "CREATE TABLE loom.chunks_rebuild\n")
    assert vcr.on_plain(PLAIN, ["embedding"]) and not vcr.on_plain(CODED, ["embedding"])
    with pytest.raises(SystemExit):
        vcr.rewrite_ddl_plain(CODED, "loom.chunks", "loom.x", ["other"])


def test_the_copy_keeps_only_a_mirrors_and_a_shadows_vector() -> None:
    keep = keeps_vector_sql()
    assert vcr.PLAIN_KEEP == keep and "acl-" in keep and "~derived" in keep
    assert vcr.plain_select(["embedding"], keep) == (
        f"SELECT * REPLACE (if({keep}, embedding, {EMPTY}) AS embedding)"
    )


def test_the_gate_hashes_the_source_as_the_twin_stores_it() -> None:
    sql = vcr.consistency_sql(
        "chunks",
        "chunks_rebuild",
        "",
        None,
        ["org", "namespace"],
        ["org"],
        ["embedding"],
        dim=DIM,
        stored=lambda c: vcr.plain_vector(c, vcr.PLAIN_KEEP),
    )
    source, twin = sql.split("FROM loom.chunks_rebuild", 1)[0], sql
    assert f"if({vcr.PLAIN_KEEP}, embedding, {EMPTY})" in source
    assert "arrayResize" not in sql and "`embedding`" in twin


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--table", "memory_chunks", "--columns", "embedding", "--plain"], vcr.PLAIN_ONLY),
        (["--table", "chunks", "--columns", "embedding,other", "--plain"], vcr.PLAIN_ONLY),
        (
            ["--table", "chunks", "--columns", "embedding", "--plain", "--chain", "LZ4"],
            vcr.PLAIN_ONLY,
        ),
        (["--table", "chunks", "--columns", "embedding"], vcr.CHUNKS_STAY_PLAIN),
    ],
)
def test_plain_is_for_the_chunks_vectors_alone_and_chunks_stays_plain(
    argv: list[str], message: str, capsys: Any
) -> None:
    with pytest.raises(SystemExit) as exit_:
        vcr.parse(argv)
    assert exit_.value.code == 2 and message in capsys.readouterr().err


@pytest.mark.parametrize("flag", ["--rollback", "--drop-pre-rebuild"])
def test_a_rollback_or_drop_of_chunks_takes_no_plain_flag(flag: str) -> None:
    assert vcr.parse(["--table", "chunks", "--columns", "embedding", flag]).table == "chunks"


def test_a_plain_run_copies_one_partition_a_statement_and_swaps(capsys: Any) -> None:
    ch = _Chunks(chunks=_live())
    assert _run(ch, "--yes") == tr.OK
    assert "CODEC(NONE)" in ch.t["chunks"]["ddl"] and "Quantized" not in ch.t["chunks"]["ddl"]
    assert ch.t["chunks_pre_rebuild"]["ddl"] == CODED
    inserts = [c for c in _writes(ch) if c.startswith("INSERT INTO loom.chunks_rebuild")]
    copies = [c.rsplit(" WHERE ", 1)[1] for c in inserts if "_partition_id" in c]
    assert copies == ["_partition_id = '202501'", "_partition_id = '202502'"]
    # the copy and the deltas after it alike store the twin's vectors
    assert all(f"if({vcr.PLAIN_KEEP}, embedding, {EMPTY}) AS embedding" in c for c in inserts)
    assert not any("round(cosineDistance" in q for q in ch.queries)  # no recall gate
    assert "recall gate: none for a plain twin" in capsys.readouterr().out
    # on the plain layout: a second run changes nothing
    ch.commands.clear()
    ch.t.pop("chunks_pre_rebuild")
    assert _run(ch, "--yes") == tr.OK and _writes(ch) == []


def test_a_partition_id_of_another_form_stops_the_copy() -> None:
    ch = _Chunks(chunks=_live())
    ch.partitions = ["202501", "1' OR 1=1"]
    with pytest.raises(SystemExit):
        vcr.VectorRebuild(
            ch, vcr.parse(["--table", "chunks", "--columns", "embedding", "--plain"])
        ).copy_parts()


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_the_partitions_a_plain_copy_reads_leave_out_patch_parts() -> None:
    """Fails when the partitions the copy reads name a patch part's, whose partition id is
    `patch-<hash>-<partition id>`: each such id would cost one copy statement that copies
    no row."""
    setup = [
        "USE loom",
        "CREATE TABLE chunks (created_at DateTime, k UInt32, v UInt32) ENGINE = MergeTree"
        " PARTITION BY toYYYYMM(created_at) ORDER BY k"
        " SETTINGS enable_block_number_column = 1, enable_block_offset_column = 1",
        "INSERT INTO chunks VALUES ('2025-01-02 00:00:00', 1, 1), ('2025-02-03 00:00:00', 2, 2)",
        "UPDATE chunks SET v = 5 WHERE k = 1",
    ]
    patched = (
        "SELECT partition_id FROM system.parts"
        " WHERE database = currentDatabase() AND table = 'chunks' AND active"
    )
    assert any(r["partition_id"].startswith("patch-") for r in run(setup, patched))
    found = run(setup, vcr.PARTITIONS_SQL, {"t": "chunks"})
    assert sorted(r["partition_id"] for r in found) == ["202501", "202502"]


def test_a_run_before_the_migration_is_refused_untouched(capsys: Any) -> None:
    ch = _Chunks(chunks=_live())
    ch.ledger = 0
    assert _run(ch, "--yes") == tr.REFUSED and _writes(ch) == []
    assert "chunk_vectors_in_copy.sql" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("fleet", "named"),
    [
        ([{"host": "web-1", "schema_version": VECTORS_IN_COPY_MIGRATION - 1}], "web-1"),
        (RuntimeError("no answer"), "could not be read"),
    ],
)
def test_a_run_beside_an_older_server_process_is_refused_untouched(
    monkeypatch: pytest.MonkeyPatch, capsys: Any, fleet: Any, named: str
) -> None:
    _fleet(monkeypatch, fleet)
    ch = _Chunks(chunks=_live())
    assert _run(ch, "--yes") == tr.REFUSED and _writes(ch) == []
    out = capsys.readouterr().out
    assert vcr.PLAIN_FLEET in out and named in out


def test_a_fleet_on_this_release_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    _fleet(monkeypatch, [{"host": "web-1", "schema_version": VECTORS_IN_COPY_MIGRATION}])
    job = vcr.VectorRebuild(
        _Chunks(chunks=_live()),
        vcr.parse(["--table", "chunks", "--columns", "embedding", "--plain"]),
    )
    assert job.plain_refusal() == ""
