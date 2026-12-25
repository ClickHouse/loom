"""An embedding rebuild writes the copy rows of each page of the chunks it re-embeds into
the twin of `loom.chunk_ivf`, and its verification refuses a copy twin short of a row
for each staged vector.

A defect these fail on: a copy row of a chunk with no vector or of a derived shadow's, a
copy row outside the fresh tier, a column of the copy left to no source, a page read
past its bounds or without FINAL, a copy twin that publishes short of the vectors its
chunks carry, a count that misses a chunk whose vector its page emptied, and a twin
filled for a table no copy copies.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

import pytest

from server.core import naming
from server.insights.domain.provider_rebuild import COPY_TWINS, REBUILD_TABLES
from server.insights.store import provider_copy_twin as twin
from server.insights.store.provider_staging import _ORDINAL, SourceSchema, StagingNames

JOB = uuid4()
COPY = StagingNames(JOB, "chunk_ivf")
CHUNKS = StagingNames(JOB, "chunks")
COLUMNS = ("org", "namespace", "set_id", "cid", "band", "source_uri", "embedding", "month")
SCHEMA = SourceSchema(uuid4(), "ReplacingMergeTree", COLUMNS, "f" * 64)
COPIED = ("org", "namespace", "source_uri", "embedding", "embedding_dim")


class _CH:
    def __init__(self, *, vectors: int = 3, copies: int = 3) -> None:
        self.defaults = [{"name": "month", "default_expression": "toYYYYMM(now())"}]
        self.counts: dict[str, Any] | None = {"vectors": vectors, "copies": copies}
        self.executed: list[tuple[str, dict[str, Any]]] = []
        self.asked: list[str] = []

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        assert sql == twin._DEFAULTS and params == {"table": "chunk_ivf"}
        return self.defaults

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any] | None:
        self.asked.append(sql)
        return self.counts

    async def execute(self, sql: str, params: Any = None) -> None:
        self.executed.append((sql, params))


@pytest.fixture(autouse=True)
def _owned(monkeypatch: pytest.MonkeyPatch) -> list[StagingNames]:
    """The plan's own snapshot and target: what `provider_staging` tests."""
    checked: list[StagingNames] = []

    async def owned(names: StagingNames, *args: Any) -> None:
        checked.append(names)

    monkeypatch.setattr(twin, "_owned", owned)
    return checked


async def _write(ch: _CH, *, after: int = 0, rows: int = 2) -> None:
    await twin.write_copy_page(
        COPY, SCHEMA, uuid4(), uuid4(), "fp", COPIED, after=after, rows=rows, ch=ch
    )  # type: ignore[arg-type]


def test_the_copy_twin_is_filled_from_the_chunks_and_staged_before_them() -> None:
    assert COPY_TWINS == {"chunk_ivf": "chunks"}
    assert REBUILD_TABLES.index("chunk_ivf") < REBUILD_TABLES.index("chunks")


async def test_each_column_is_the_chunks_own_or_the_live_default_in_the_fresh_tier() -> None:
    assert await twin.copy_columns(COPY, SCHEMA, COPIED, _CH()) == [  # type: ignore[arg-type]
        ("org", "`org`"),
        ("namespace", "`namespace`"),
        ("set_id", "0"),
        ("cid", "0"),
        ("band", "0"),
        ("source_uri", "`source_uri`"),
        ("embedding", "`embedding`"),
        ("month", "toYYYYMM(now())"),
    ]


async def test_a_copy_column_with_no_source_refuses() -> None:
    ch = _CH()
    ch.defaults = []
    with pytest.raises(ValueError, match="month"):
        await twin.copy_columns(COPY, SCHEMA, COPIED, ch)  # type: ignore[arg-type]


async def test_a_page_copies_the_rows_it_wrote_that_carry_a_vector_outside_a_shadow(
    _owned: list[StagingNames],
) -> None:
    ch = _CH()
    await _write(ch, after=512, rows=2)
    [(sql, params)] = ch.executed
    assert _owned == [COPY]
    assert sql.startswith(f"INSERT INTO loom.{COPY.target} (`{_ORDINAL}`, `org`, ")
    assert f"SELECT `{_ORDINAL}`, `org` AS `org`, " in sql and "0 AS `set_id`" in sql
    assert f" FROM loom.{CHUNKS.target} FINAL WHERE {_ORDINAL} > {{after:UInt64}} " in sql
    assert f"AND {_ORDINAL} <= {{last:UInt64}} " in sql
    assert "embedding_dim > 0 AND length(embedding) = embedding_dim" in sql
    assert f"NOT {naming.shadow_name_sql()}" in sql
    assert params == {"after": 512, "last": 514}


@pytest.mark.parametrize(("after", "rows"), [(-1, 1), (0, 0), (0, 513), (True, 1)])
async def test_a_page_out_of_bounds_writes_nothing(
    after: Any, rows: int, _owned: list[StagingNames]
) -> None:
    ch = _CH()
    with pytest.raises(ValueError, match="bounds"):
        await _write(ch, after=after, rows=rows)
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
