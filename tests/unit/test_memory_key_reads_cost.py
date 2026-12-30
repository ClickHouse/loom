"""What a read of `loom.memory` by an exact key that names no identity reads, in
clickhouse-local with the table as schema.sql has it. The sort key puts agent, user_id
and session_id before the key, so through the sort key such a read narrows to its
namespace and no further. Here the keys differ only in two short numbers, whose 3-grams
every granule holds, so the `memory_key_ngram` index drops no granule either. The
namespace holds 8,000 rows in 250 sessions, each key on one row, in 63 granules of 128
rows.

- `memory_key_ngram` alone narrows nothing: a read that ignores `memory_key_bloom` reads
  every row of the namespace;
- `reads.rows_at_keys` (FINAL, by key) and `usage.newest_key_ids` (FINAL, by namespace
  and key, with and without a label condition) answer the key's row and read at most two
  of `memory_key_bloom`'s blocks of four granules.

A defect these fail on: no index on the exact key, or one a FINAL read does not use.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.core.label_scope import LabelScope
from server.memory.store import reads, usage
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, rows_read, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, NS = "o1", "n1"
ROWS = 8_000
# The table's index_granularity times the bloom filter index's GRANULARITY.
BLOCK = 128 * 4
# Row n's key: unique for n below 97 * 89, with 3-grams every granule holds.
_KEY = "concat('k_', toString(number % 97), '_', toString(number % 89))"
_ROWS = (
    "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
    " memory_type, value, version)"
    f" SELECT '{ORG}', '{NS}', 'a1', concat('u', toString(intDiv(number, 32) % 30)),"
    f" concat('s', toString(intDiv(number, 32))), {_KEY}, 'fact', 'v', 1"
    f" FROM numbers({ROWS})"
)
KEY = f"k_{4321 % 97}_{4321 % 89}"


class Measured:
    """A client over the database kept under `path` that keeps the rows each statement
    read."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.read: list[int] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, *, settings: Any = None
    ) -> list[dict[str, Any]]:
        rows, read = rows_read(sql, params, path=self.path, settings=settings)
        self.read.append(read)
        return rows


@pytest.fixture
def ch(tmp_path: Path) -> Measured:
    run([ddl("memory"), _ROWS], "SELECT 1", path=tmp_path)
    return Measured(tmp_path)


def test_the_keys_defeat_the_ngram_index(ch: Measured) -> None:
    rows, read = rows_read(
        "SELECT memory_key FROM loom.memory FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {k:String}",
        {"org": ORG, "ns": NS, "k": KEY},
        path=ch.path,
        settings={"ignore_data_skipping_indices": "memory_key_bloom"},
    )
    assert rows == [{"memory_key": KEY}]
    assert read == ROWS


async def test_a_read_by_key_reads_the_blocks_that_hold_it(ch: Measured) -> None:
    rows = await reads.rows_at_keys(
        ORG,
        NS,
        [KEY],
        label=LabelScope(targets=(NS,)),
        ch=ch,  # type: ignore[arg-type]
    )
    assert [r["memory_key"] for r in rows] == [KEY]
    assert ch.read[-1] <= 2 * BLOCK


@pytest.mark.parametrize("label", [None, LabelScope(targets=(NS,))])
async def test_the_newest_row_of_a_key_reads_the_blocks_that_hold_it(
    ch: Measured, label: LabelScope | None
) -> None:
    rows = await usage.newest_key_ids(
        ORG,
        {NS: [KEY]},
        label=label,
        ch=ch,  # type: ignore[arg-type]
    )
    assert [(r["namespace"], r["memory_key"]) for r in rows] == [(NS, KEY)]
    assert ch.read[-1] <= 2 * BLOCK
