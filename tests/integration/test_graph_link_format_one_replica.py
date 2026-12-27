"""A namespace's graph link format kept in a replicated table with one replica
(`loom.graph_link_formats` on a self-hosted cluster of one node), against ClickHouse."""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest

from server.core import ch as ch_core
from server.memory.store import graph_projections as gp
from tests.integration._resources import ch_client_from_env

MIGRATIONS = Path(__file__).resolve().parents[2] / "schemas" / "migrations"


@pytest.mark.asyncio
async def test_the_first_format_of_a_namespace_lands_on_a_table_with_one_replica(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the format is kept with `insert_quorum = 'auto'` on a table with one
    replica: ClickHouse waits out `insert_quorum_timeout`, refuses the insert with code
    319, and the namespace's first write leaves no link. In a database of its own, which
    it drops."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    database = f"loom_it_format_{uuid.uuid4().hex[:12]}"
    table = f"{database}.graph_link_formats"
    (migration,) = MIGRATIONS.glob("*_graph_link_formats.sql")
    ddl = migration.read_text().replace(gp.FORMATS, table)
    single = "ENGINE = ReplacingMergeTree(recorded_at)"
    assert single in ddl
    replicated = (
        f"ENGINE = ReplicatedReplacingMergeTree('/clickhouse/tables/{database}/t', 'r1', "
        "recorded_at)"
    )
    admin = ch_client_from_env(database="")
    ch = ch_core.CHClient()
    await ch.connect()
    try:
        admin.command(f"CREATE DATABASE {database}")
        admin.command(ddl.replace(single, replicated))
        monkeypatch.setattr(gp, "_KEPT", gp._KEPT.replace(gp.FORMATS, table))
        monkeypatch.setattr(gp, "FORMATS", table)

        await gp.keep_link_format("o", "first", gp.LINK_FORMAT, ch=ch)
        await gp.keep_link_format("o", "legacy", gp.LEGACY, ch=ch)
        # A sequential read finds each, as the next claim of the namespace does.
        assert await gp._kept(ch, "o", "first") == gp.LINK_FORMAT
        assert await gp._kept(ch, "o", "legacy") == gp.LEGACY
        # A format already stored is not stored again.
        await gp.keep_link_format("o", "first", gp.LINK_FORMAT, ch=ch)
        assert int(admin.command(f"SELECT count() FROM {table}")) == 2
    finally:
        await ch.disconnect()
        admin.command(f"DROP DATABASE IF EXISTS {database} SYNC")
        admin.close()
