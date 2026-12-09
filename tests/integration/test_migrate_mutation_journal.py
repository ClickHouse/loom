"""The migration mutation journal against a live ClickHouse: a statement whose
mutation outlives the wait is journaled under its own mutation id, a rerun waits on
that mutation instead of issuing the statement again, and every statement kind's
mutation is matched to its statement on the release under test (the formatter and
`system.mutations.command` space a statement differently, and a new release may
change either). Each case migrates one file from its own directory with a 2 s wait,
on a seeded table whose merges are stopped so its mutation cannot finish.

Skips cleanly when LOOM_CH_HOST is unset."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.skipif(
    not os.environ.get("LOOM_CH_HOST"),
    reason="LOOM_CH_HOST not set — integration tests require a live CH",
)


def _migrate(mig_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "server.core.schema.migrate", "--migrations-dir", str(mig_dir)]
        + list(args),
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT), "LOOM_MIGRATE_MUTATION_WAIT_S": "2"},
        capture_output=True,
        text=True,
        timeout=300,
    )


@pytest.fixture
def seeded(ch_client: Any, tmp_path: Path) -> Iterator[tuple[str, str, Path]]:
    """(table, migration file name, its directory): a seeded table with a minmax index
    and a projection, merges stopped. Dropped, with the file's ledger and journal rows,
    when the test ends."""
    tag = uuid.uuid4().hex[:8]
    table, name = f"_itest_journal_{tag}", f"1999_itest_journal_{tag}.sql"
    ch_client.command(
        f"CREATE TABLE loom.{table} (id UInt64, v String, c UInt8, "
        "INDEX v_idx v TYPE minmax GRANULARITY 1) ENGINE = MergeTree ORDER BY id"
    )
    ch_client.command(f"INSERT INTO loom.{table} SELECT number, 'a', number % 2 FROM numbers(100)")
    ch_client.command(f"SYSTEM STOP MERGES loom.{table}")
    mig_dir = tmp_path / "migrations"
    mig_dir.mkdir()
    try:
        yield table, name, mig_dir
    finally:
        ch_client.command(f"DROP TABLE IF EXISTS loom.{table} SYNC")
        for ledger in ("_migrations", "_migration_mutations"):
            ch_client.command(
                f"ALTER TABLE loom.{ledger} DELETE WHERE filename = {{f:String}} "
                "SETTINGS mutations_sync = 2",
                parameters={"f": name},
            )


def _mutations(ch: Any, table: str) -> list[tuple[str, str]]:
    return [
        (str(r[0]), str(r[1]))
        for r in ch.query(
            "SELECT mutation_id, command FROM system.mutations "
            "WHERE database = currentDatabase() AND table = {t:String} ORDER BY create_time",
            parameters={"t": table},
        ).result_rows
    ]


def _journal(ch: Any, name: str) -> list[str]:
    rows = ch.query(
        "SELECT mutation_id FROM loom._migration_mutations FINAL WHERE filename = {f:String}",
        parameters={"f": name},
        settings={"select_sequential_consistency": 1},
    ).result_rows
    return sorted(str(r[0]) for r in rows)


def _recorded(ch: Any, name: str) -> bool:
    rows = ch.query(
        "SELECT count() FROM loom._migrations FINAL WHERE filename = {f:String}",
        parameters={"f": name},
    ).result_rows
    return bool(rows[0][0])


def test_a_rerun_waits_on_the_running_mutation_instead_of_issuing_it_again(
    ch_client: Any, seeded: tuple[str, str, Path]
) -> None:
    table, name, mig_dir = seeded
    (mig_dir / name).write_text(f"ALTER TABLE loom.{table} UPDATE v = 'x' WHERE id IN (1, 2);\n")

    first = _migrate(mig_dir)
    assert first.returncode == 1, first.stdout + first.stderr
    assert "the next run waits on them" in first.stderr, first.stderr
    mutations = _mutations(ch_client, table)
    assert len(mutations) == 1 and "UPDATE" in mutations[0][1], mutations
    assert _journal(ch_client, name) == [mutations[0][0]]

    second = _migrate(mig_dir)
    assert second.returncode == 1, second.stdout + second.stderr
    assert "an earlier run started" in second.stdout, second.stdout
    assert _mutations(ch_client, table) == mutations

    ch_client.command(f"SYSTEM START MERGES loom.{table}")
    third = _migrate(mig_dir)
    assert third.returncode == 0, third.stdout + third.stderr
    assert _mutations(ch_client, table) == mutations  # not issued again
    assert _recorded(ch_client, name)
    rows = ch_client.query(f"SELECT count() FROM loom.{table} WHERE v = 'x'").result_rows
    assert rows[0][0] == 2


@pytest.mark.parametrize(
    "statement",
    [
        "ALTER TABLE loom.{t} UPDATE v = 'y' WHERE id IN (3, 4)",
        "ALTER TABLE loom.{t} DELETE WHERE id = 5",
        "ALTER TABLE loom.{t} MATERIALIZE INDEX v_idx",
        "ALTER TABLE loom.{t} MATERIALIZE PROJECTION by_v",
        "DELETE FROM loom.{t} WHERE c = 1",
    ],
)
def test_each_statement_kind_journals_its_own_mutation(
    ch_client: Any, seeded: tuple[str, str, Path], statement: str
) -> None:
    table, name, mig_dir = seeded
    if "PROJECTION" in statement:
        # A lightweight delete refuses a table with a projection, so only this case adds one.
        ch_client.command(
            f"ALTER TABLE loom.{table} ADD PROJECTION by_v (SELECT * ORDER BY v)",
            settings={"alter_sync": 2},
        )
    (mig_dir / name).write_text(statement.format(t=table) + ";\n")

    r = _migrate(mig_dir)
    assert r.returncode == 1, r.stdout + r.stderr
    mutations = _mutations(ch_client, table)
    assert len(mutations) == 1, mutations
    assert _journal(ch_client, name) == [mutations[0][0]], (mutations, r.stdout + r.stderr)
    assert not _recorded(ch_client, name)


@pytest.mark.slow
def test_a_fresh_schema_has_the_journal_before_its_first_mutation(ch_client: Any) -> None:
    """`--target 26` stops below 027, the first file that starts a mutation; the
    journal is there all the same, and the full run journals 027's MATERIALIZE INDEX."""
    tag = uuid.uuid4().hex[:8]
    schema, telemetry = f"loomitest_{tag}", f"loomitest_{tag}_telemetry"
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT),
        "LOOM_ENV_FILE": "",
        "LOOM_CH_DATABASE": schema,
        "LOOM_CH_TELEMETRY_DATABASE": telemetry,
    }

    def migrate(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "server.core.schema.migrate", *args],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=900,
        )

    try:
        ch_client.command(f"CREATE DATABASE {schema}")
        r = migrate("--target", "26")
        assert r.returncode == 0, r.stdout + r.stderr
        tables = ch_client.query(
            "SELECT name FROM system.tables WHERE database = {d:String} AND name = "
            "'_migration_mutations'",
            parameters={"d": schema},
        ).result_rows
        assert tables == [("_migration_mutations",)]

        r = migrate()
        assert r.returncode == 0, r.stdout + r.stderr
        rows = ch_client.query(
            f"SELECT j.table, j.mutation_id, m.command FROM {schema}._migration_mutations AS j "
            "INNER JOIN system.mutations AS m ON m.database = {d:String} "
            "AND m.table = j.table AND m.mutation_id = j.mutation_id "
            "WHERE j.filename = '027_run_id_indexes.sql'",
            parameters={"d": schema},
        ).result_rows
        assert len(rows) == 1 and "MATERIALIZE INDEX" in str(rows[0][2]), rows
    finally:
        ch_client.command(f"DROP DATABASE IF EXISTS {schema} SYNC")
        ch_client.command(f"DROP DATABASE IF EXISTS {telemetry} SYNC")
