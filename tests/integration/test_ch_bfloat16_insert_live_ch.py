"""BFloat16 vectors written through `CHClient.insert` with the numpy writer
(`server.core.ch._encode_bfloat16_with_numpy`) are stored with the bits the driver's own
writer stores: each value's Float32 cut to its upper 16 bits, signed zeros and subnormals
kept apart, empty vectors empty.

Skips cleanly when LOOM_CH_HOST is unset.
"""

from __future__ import annotations

import inspect
import os
import struct
import uuid
from collections.abc import AsyncIterator

import pytest
from clickhouse_connect.datatypes.numeric import BFloat16

from server.core.ch import get_client
from tests.unit.test_ch_bfloat16_writes import ROUND_TRIP, WIDE, stored_bits

pytestmark = pytest.mark.skipif(
    not os.environ.get("LOOM_CH_HOST"),
    reason="LOOM_CH_HOST not set — integration tests require a live CH",
)


@pytest.fixture
async def table() -> AsyncIterator[str]:
    ch = get_client()
    await ch.connect()
    name = f"loom._bf16_round_trip_{uuid.uuid4().hex[:12]}"
    await ch.execute(
        f"CREATE TABLE {name} (k UInt8, i UInt8, v Array(BFloat16)) "
        "ENGINE = MergeTree ORDER BY (k, i)"
    )
    try:
        yield name
    finally:
        await ch.execute(f"DROP TABLE IF EXISTS {name}")
        await ch.disconnect()


async def test_vectors_read_back_as_the_driver_stored_them(
    table: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    ch = get_client()

    def rows(k: int) -> list[dict[str, object]]:
        return [{"k": k, "i": i, "v": v} for i, v in enumerate(ROUND_TRIP)]

    await ch.insert(table, rows(1))
    with monkeypatch.context() as patch:
        own = inspect.unwrap(BFloat16._write_column_binary)
        assert own is not BFloat16._write_column_binary
        patch.setattr(BFloat16, "_write_column_binary", own)
        await ch.insert(table, rows(2))
    stored = await ch.query_all(
        f"SELECT k, i, arrayMap(x -> reinterpretAsUInt32(toFloat32(x)), v) AS bits, v "
        f"FROM {table} ORDER BY k, i"
    )
    expected = stored_bits(ROUND_TRIP)
    by_writer = {k: [list(r["bits"]) for r in stored if r["k"] == k] for k in (1, 2)}
    assert by_writer == {1: expected, 2: expected}
    truncated = [[struct.unpack("<f", struct.pack("<I", b))[0] for b in row] for row in expected]
    assert [list(r["v"]) for r in stored if r["k"] == 1] == truncated
    assert [len(r["v"]) for r in stored if r["k"] == 1] == [len(v) for v in ROUND_TRIP]
    assert len(stored[-1]["v"]) == len(WIDE) == 3072
