"""A new Postgres-mode deployment against a live ClickHouse: every migration file applies
to an empty database under LOOM_STORAGE_AUTHORITY=postgres, and the memory tables and the
tenant tables without a vector index end with no partition key and the files' sort keys.

The migration runner reads no Postgres, so the case needs only a ClickHouse. Skips cleanly
when LOOM_CH_HOST is unset."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

from server.core.paths import MIGRATIONS_DIR
from server.core.schema.partition_layout import TENANT_PARTITIONED, UNPARTITIONED
from tests.unit.schema_ddl import ddl

pytestmark = [
    pytest.mark.slow,
    pytest.mark.lite_differs("Loom Lite runs under the ClickHouse authority alone"),
    pytest.mark.skipif(
        not os.environ.get("LOOM_CH_HOST"),
        reason="LOOM_CH_HOST not set — integration tests require a live CH",
    ),
]

ROOT = Path(__file__).resolve().parents[2]


def _sort_key(table: str) -> str:
    """The table's sort key in the schema dump, as system.tables prints it."""
    found = re.search(r"^ORDER BY (.+)$", ddl(table), re.M)
    assert found, table
    return found.group(1).removeprefix("(").removesuffix(")")


def test_a_new_postgres_deployment_creates_the_tables_unpartitioned(ch_client: Any) -> None:
    tag = uuid.uuid4().hex[:8]
    schema, telemetry = f"loomitest_layout_{tag}", f"loomitest_layout_{tag}_telemetry"
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT),
        "LOOM_ENV_FILE": "",
        "LOOM_CH_DATABASE": schema,
        "LOOM_CH_TELEMETRY_DATABASE": telemetry,
        "LOOM_STORAGE_AUTHORITY": "postgres",
    }
    try:
        ch_client.command(f"CREATE DATABASE {schema}")
        done = subprocess.run(
            [sys.executable, "-m", "server.cli", "migrate"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=900,
        )
        assert done.returncode == 0, done.stdout + done.stderr
        assert "created with no partition key" in done.stdout

        files = len(list(MIGRATIONS_DIR.glob("*.sql")))
        ledger = ch_client.query(f"SELECT count() FROM {schema}._migrations FINAL").result_rows
        assert ledger[0][0] == files
        rows = ch_client.query(
            "SELECT name, partition_key, sorting_key FROM system.tables "
            "WHERE database = {d:String} AND name IN {t:Array(String)}",
            parameters={"d": schema, "t": sorted(TENANT_PARTITIONED.keys() | UNPARTITIONED)},
        ).result_rows
        live = {str(name): (str(part), str(order)) for name, part, order in rows}
        assert live.keys() == TENANT_PARTITIONED.keys() | UNPARTITIONED
        for name, (part, order) in live.items():
            assert order == _sort_key(name), name
            assert part == ("" if name in UNPARTITIONED else TENANT_PARTITIONED[name]), name
    finally:
        ch_client.command(f"DROP DATABASE IF EXISTS {schema} SYNC")
        ch_client.command(f"DROP DATABASE IF EXISTS {telemetry} SYNC")
