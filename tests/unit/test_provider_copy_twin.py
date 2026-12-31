"""An embedding rebuild writes the copy rows of each page of the chunks it re-embeds into
the twin of `loom.chunk_ivf`, and its verification refuses a copy twin short of a row
for each staged vector.

A defect these fail on: a copy row of a chunk with no vector or of a derived shadow's, a
copy row outside the fresh tier, a column of the copy left to no source, a vector read
from the staged chunks (which a page may stage without it) rather than from the page, a
page out of its bounds, a statement for a page with nothing to copy, a copy twin that
publishes short of the vectors its chunks carry, a count that misses a chunk whose vector
its page emptied, and a twin filled for a table no copy copies.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from server.core import naming
from server.insights.domain.provider_rebuild import COPY_TWINS, REBUILD_TABLES
from server.insights.store import provider_copy_twin as twin
from server.insights.store.provider_staging import _ORDINAL, SourceSchema, StagingNames
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl_less_vector_codec

JOB = uuid4()
COPY = StagingNames(JOB, "chunk_ivf")
CHUNKS = StagingNames(JOB, "chunks")
COLUMNS = ("org", "namespace", "set_id", "cid", "band", "source_uri", "embedding", "month")
SCHEMA = SourceSchema(uuid4(), "ReplacingMergeTree", COLUMNS, "f" * 64)
COPIED = ("org", "namespace", "source_uri", "embedding", "embedding_dim")
MIRROR = "acl-0123456789abcdef01234567"


class _CH:
    def __init__(self, *, vectors: int = 3, copies: int = 3) -> None:
        self.defaults = [{"name": "month", "default_expression": "toYYYYMM(now())"}]
        self.counts: dict[str, Any] | None = {"vectors": vectors, "copies": copies}
        self.executed: list[tuple[str, Any]] = []
        self.asked: list[str] = []

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        assert sql == twin._DEFAULTS and params == {"table": "chunk_ivf"}
        return self.defaults

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any] | None:
        self.asked.append(sql)
        return self.counts

    async def execute(self, sql: str, params: Any = None, *, external_data: Any = None) -> None:
        self.executed.append((sql, external_data))


@pytest.fixture(autouse=True)
def _owned(monkeypatch: pytest.MonkeyPatch) -> list[StagingNames]:
    """The plan's own snapshot and target: what `provider_staging` tests."""
    checked: list[StagingNames] = []

    async def owned(names: StagingNames, *args: Any) -> None:
        checked.append(names)

    monkeypatch.setattr(twin, "_owned", owned)
    return checked


def _row(
    ordinal: int, namespace: str = "docs", vector: tuple[float, ...] = (0.6, 0.8)
) -> dict[str, Any]:
    return {
        _ORDINAL: ordinal,
        "org": "acme",
        "namespace": namespace,
        "source_uri": f"{namespace}/doc",
        "embedding": list(vector),
        "embedding_dim": len(vector),
    }


async def _write(ch: _CH, rows: list[dict[str, Any]], *, after: int = 0) -> None:
    await twin.write_copy_page(
        COPY, SCHEMA, uuid4(), uuid4(), "fp", COPIED, rows, after=after, ch=ch
    )  # type: ignore[arg-type]


def test_the_copy_twin_is_filled_from_the_chunks_and_staged_before_them() -> None:
    assert COPY_TWINS == {"chunk_ivf": "chunks"}
    assert REBUILD_TABLES.index("chunk_ivf") < REBUILD_TABLES.index("chunks")


async def test_each_column_is_the_chunks_own_or_the_live_default_in_the_fresh_tier() -> None:
    read = {c: f"source.`{c}`" for c in COPIED}
    assert await twin.copy_columns(COPY, SCHEMA, read, _CH()) == [  # type: ignore[arg-type]
        ("org", "source.`org`"),
        ("namespace", "source.`namespace`"),
        ("set_id", "0"),
        ("cid", "0"),
        ("band", "0"),
        ("source_uri", "source.`source_uri`"),
        ("embedding", "source.`embedding`"),
        ("month", "toYYYYMM(now())"),
    ]


async def test_a_copy_column_with_no_source_refuses() -> None:
    ch = _CH()
    ch.defaults = []
    with pytest.raises(ValueError, match="month"):
        await twin.copy_columns(COPY, SCHEMA, dict.fromkeys(COPIED, "x"), ch)  # type: ignore[arg-type]


async def test_a_page_copies_its_rows_that_carry_a_vector_outside_a_shadow_from_the_page(
    _owned: list[StagingNames],
) -> None:
    """The vector comes from the page, which may stage its chunks without it, and every
    other column from the chunks' snapshot; a mirror's chunk is copied, a derived
    shadow's and a stub are not."""
    ch = _CH()
    rows = [
        _row(513),
        _row(514, naming.shadow_of("docs")),
        _row(515, vector=()),
        _row(516, MIRROR, (0.8, 0.6)),
    ]
    await _write(ch, rows, after=512)
    [(sql, updates)] = ch.executed
    assert _owned == [COPY]
    assert sql.startswith(f"INSERT INTO loom.{COPY.target} (`{_ORDINAL}`, `org`, ")
    assert f"SELECT source.`{_ORDINAL}`, source.`org` AS `org`, " in sql
    assert "0 AS `set_id`" in sql and "toYYYYMM(now()) AS `month`" in sql
    assert "updates.`embedding` AS `embedding`" in sql
    assert f" FROM loom.{CHUNKS.snapshot} AS source INNER JOIN provider_updates AS updates " in sql
    assert f"ON source.`{_ORDINAL}` = updates.`{_ORDINAL}` " in sql
    assert "FINAL" not in sql
    [external] = updates.files
    assert [json.loads(line) for line in external.data.splitlines()] == [
        {_ORDINAL: 513, "embedding": [0.6, 0.8], "embedding_dim": 2},
        {_ORDINAL: 516, "embedding": [0.8, 0.6], "embedding_dim": 2},
    ]
    assert "org" not in external.structure


async def test_a_page_with_nothing_to_copy_sends_no_statement(
    _owned: list[StagingNames],
) -> None:
    ch = _CH()
    await _write(ch, [_row(1, naming.shadow_of("docs")), _row(2, vector=())])
    assert ch.executed == [] and _owned == []


_COLUMNS = (
    "SELECT name FROM system.columns WHERE database = 'loom' AND table = {t:String} "
    "AND default_kind NOT IN ('MATERIALIZED', 'ALIAS') ORDER BY position"
)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_pages_copy_rows_take_its_vectors_and_the_snapshots_other_columns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On clickhouse-local against the real tables: each copy row takes its vector and
    model from the page, every other column of the chunk from the `chunks` snapshot, the
    fresh tier, and the partition key the live table's default gives it, whose expression
    reads the columns the statement names."""
    monkeypatch.setattr(twin, "_DEFAULTS", twin._DEFAULTS.replace("currentDatabase()", "'loom'"))
    copy, snapshot = f"loom.{COPY.target}", f"loom.{CHUNKS.snapshot}"
    ch = KeptCH(
        tmp_path,
        ddl_less_vector_codec("chunks"),
        ddl_less_vector_codec("chunk_ivf"),
        f"CREATE TABLE {snapshot} ENGINE = MergeTree ORDER BY {_ORDINAL} "
        f"EMPTY AS SELECT toUInt64(0) AS {_ORDINAL}, * FROM loom.chunks",
        f"CREATE TABLE {copy} ENGINE = ReplacingMergeTree ORDER BY {_ORDINAL} "
        f"EMPTY AS SELECT toUInt64(0) AS {_ORDINAL}, * FROM loom.chunk_ivf",
    )
    for ordinal, ns in enumerate(["docs", naming.shadow_of("docs"), MIRROR], start=1):
        await ch.insert(
            snapshot,
            [
                {
                    _ORDINAL: ordinal,
                    "org": "acme",
                    "namespace": ns,
                    "source_uri": f"{ns}/doc",
                    "chunk_idx": 4,
                    "doc_version": 2,
                    "content": "text",
                    "embedding_model": "old-model",
                    "embedding_dim": 2,
                    "embedding": [0.6, 0.8],
                    "created_at": "2026-01-02 03:04:05",
                }
            ],
        )
    copied = tuple(r["name"] for r in await ch.query_all(_COLUMNS, {"t": "chunks"}))
    columns = tuple(r["name"] for r in await ch.query_all(_COLUMNS, {"t": "chunk_ivf"}))
    rows = await ch.query_all(f"SELECT * FROM {snapshot} ORDER BY {_ORDINAL}")
    page = [
        {**r, "embedding_model": "new-model", "embedding": [0.5, 0.25 * r[_ORDINAL]]} for r in rows
    ]
    schema = SourceSchema(uuid4(), "ReplacingMergeTree", columns, "f" * 64)

    await twin.write_copy_page(COPY, schema, uuid4(), uuid4(), "fp", copied, page, after=0, ch=ch)

    assert await ch.query_all(
        f"SELECT {_ORDINAL} AS o, namespace, source_uri, chunk_idx, doc_version, "
        "embedding_model, embedding, set_id, cid, band, created_at, "
        f"part_key = cityHash64(org, namespace) % 64 AS keyed FROM {copy} FINAL ORDER BY o"
    ) == [
        {
            "o": o,
            "namespace": ns,
            "source_uri": f"{ns}/doc",
            "chunk_idx": 4,
            "doc_version": 2,
            "embedding_model": "new-model",
            "embedding": [0.5, 0.25 * o],
            "set_id": 0,
            "cid": 0,
            "band": 0,
            "created_at": rows[0]["created_at"],
            "keyed": 1,
        }
        for o, ns in ((1, "docs"), (3, MIRROR))
    ]


@pytest.mark.parametrize(
    ("after", "ordinals"), [(-1, [0]), (0, []), (0, list(range(1, 514))), (True, [2]), (0, [2])]
)
async def test_a_page_out_of_bounds_writes_nothing(
    after: Any, ordinals: list[int], _owned: list[StagingNames]
) -> None:
    ch = _CH()
    with pytest.raises(ValueError, match="bounds|ordinals"):
        await _write(ch, [_row(o) for o in ordinals], after=after)
    assert ch.executed == [] and _owned == []


async def test_a_copy_twin_with_a_row_for_each_vector_passes() -> None:
    assert await twin.verify_copy_twin(COPY, SCHEMA, uuid4(), uuid4(), "fp", ch=_CH()) == 3  # type: ignore[arg-type]


async def test_the_verification_counts_a_chunk_whose_page_emptied_its_vector() -> None:
    """A page writes its chunks again without the vectors their copy rows hold, each
    width kept: the vectors counted are the positive widths, not the stored vectors."""
    ch = _CH()
    await twin.verify_copy_twin(COPY, SCHEMA, uuid4(), uuid4(), "fp", ch=ch)  # type: ignore[arg-type]
    [sql] = ch.asked
    counted = f"embedding_dim > 0 AND NOT {naming.shadow_name_sql()}) AS vectors"
    assert f"FROM loom.{CHUNKS.target} FINAL WHERE {counted}" in sql
    assert "length(embedding)" not in sql


@pytest.mark.parametrize(("vectors", "copies"), [(3, 2), (2, 3)])
async def test_a_copy_twin_short_or_over_refuses(vectors: int, copies: int) -> None:
    ch = _CH(vectors=vectors, copies=copies)
    with pytest.raises(ValueError, match="has not finished writing the copy"):
        await twin.verify_copy_twin(COPY, SCHEMA, uuid4(), uuid4(), "fp", ch=ch)  # type: ignore[arg-type]


async def test_an_unread_count_refuses() -> None:
    ch = _CH()
    ch.counts = None
    with pytest.raises(ValueError, match="unknown"):
        await twin.verify_copy_twin(COPY, SCHEMA, uuid4(), uuid4(), "fp", ch=ch)  # type: ignore[arg-type]


async def test_only_a_copy_is_filled_from_another_tables_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.undo()  # the module's own ownership check
    with pytest.raises(ValueError, match="Only a vector copy"):
        await twin._owned(CHUNKS, SCHEMA, UUID(int=1), UUID(int=2), "fp", _CH())  # type: ignore[arg-type]
