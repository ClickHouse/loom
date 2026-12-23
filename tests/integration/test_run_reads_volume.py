"""The run record's size on disk: a hundredth of a busy day's mix
(`bench/scale_run_reads.py`) takes at most 200 compressed bytes a row."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from bench import scale_run_reads
from tests.integration._resources import ch_client_from_env, unique_org


@pytest.fixture
def raw() -> Iterator[Any]:
    client = ch_client_from_env()
    try:
        yield client
    finally:
        client.close()


def test_a_row_takes_at_most_200_compressed_bytes(raw: Any) -> None:
    org = unique_org("runvolume")
    written = scale_run_reads.write_days(raw, org, 1, scale=0.01)
    assert written >= 5_000
    raw.command("OPTIMIZE TABLE loom.run_reads FINAL")
    total = int(raw.query("SELECT count() FROM loom.run_reads").result_rows[0][0])
    assert scale_run_reads.table_bytes(raw) / total <= 200
