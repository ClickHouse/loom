#!/usr/bin/env python3
"""The content tier of a CI or local server under the Postgres authority, on the stores its
environment names (LOOM_CH_*, LOOM_PG_DSN), in two steps
(docs/development/testing.md#the-content-tier):

- `replicas`, after `loom migrate` and before any Loom process starts: the cell's batch
  log, `loom.content_batch_logs`, moves to ReplicatedMergeTree with two replicas through
  the server's embedded Keeper: the table Loom writes, and a replica in database
  `<database>_batch_log_replica` of the same server. A server with a writer listener starts
  only on two active replicas (`batch_logs.check_replicated`), so one is not enough. The
  rows the table held are kept.
- `shard`, once the first server boot recorded the Postgres authority, which every `loom`
  command checks: `loom content shard add` registers database `<database>_content_1` of the
  same server as a pooled shard of warehouse `ci-pooled`, and makes its tables.

Each server needs LOOM_CONTENT_WRITER_PORT, LOOM_CONTENT_WRITER_SECRET and, once a shard is
registered, LOOM_CONTENT_BACKUP_DESTINATION. Either step run again changes nothing.

Usage:
    python dev/ci_content_tier.py replicas
    python dev/ci_content_tier.py shard
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from server.core import ch_names, pg  # noqa: E402
from server.core.schema import migrate  # noqa: E402
from server.settings import settings  # noqa: E402

if TYPE_CHECKING:
    from clickhouse_connect.driver.client import Client

WAREHOUSE = "ci-pooled"
TABLE = "loom.content_batch_logs"


def replicated_engine(engine_full: str, path: str, replica: str) -> str:
    """The `engine_full` of a MergeTree table as the engine of replica `replica` at Keeper
    path `path`, with the same keys, TTL and settings."""
    clauses = engine_full.removeprefix("MergeTree").removeprefix("()")
    if clauses == engine_full or clauses[:1] not in ("", " "):
        raise ValueError(f"not a MergeTree engine: {engine_full}")
    return f"ReplicatedMergeTree('{path}', '{replica}'){clauses}"


def replicate_batch_log(client: Client) -> bool:
    """Move the batch log to two replicas; False when it is replicated already."""
    db = ch_names.database()
    rows = client.query(
        "SELECT engine, engine_full FROM system.tables "
        "WHERE database = {db:String} AND name = 'content_batch_logs'",
        parameters={"db": db},
    ).result_rows
    if not rows:
        raise SystemExit(f"ci_content_tier: {TABLE} does not exist: run `loom migrate` first")
    engine, engine_full = str(rows[0][0]), str(rows[0][1])
    if engine.startswith(("Replicated", "Shared")):
        return False
    # A path of its own, so no replica an earlier table of this name left can join it.
    path = f"/clickhouse/tables/{db}_content_batch_logs/{uuid.uuid4().hex}"
    replica_db = f"`{db}_batch_log_replica`"
    new = f"{TABLE}_replicated"
    for statement in (
        f"DROP DATABASE IF EXISTS {replica_db} SYNC",
        f"DROP TABLE IF EXISTS {new} SYNC",
        f"CREATE TABLE {new} AS {TABLE} ENGINE = {replicated_engine(engine_full, path, 'r1')}",
        f"INSERT INTO {new} SELECT * FROM {TABLE}",
        f"EXCHANGE TABLES {TABLE} AND {new}",
        f"DROP TABLE {new} SYNC",
        f"CREATE DATABASE {replica_db}",
        f"CREATE TABLE {replica_db}.content_batch_logs AS {TABLE} "
        f"ENGINE = {replicated_engine(engine_full, path, 'r2')}",
        f"SYSTEM SYNC REPLICA {replica_db}.content_batch_logs",
    ):
        client.command(statement)
    return True


def shard_add_command() -> list[str]:
    """The `loom content shard add` of the pooled shard."""
    return [
        *(sys.executable, "-m", "server.cli", "content", "shard", "add"),
        *("--warehouse", WAREHOUSE, "--database", f"{ch_names.database()}_content_1"),
        *("--writer", f"{settings.ch_host}:{settings.ch_port}", "--apply"),
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="The content tier of a Postgres-mode server.")
    parser.add_argument("step", choices=("replicas", "shard"))
    step = parser.parse_args(argv).step
    if not pg.enabled():
        print("ci_content_tier: needs LOOM_STORAGE_AUTHORITY=postgres", file=sys.stderr)
        return 2
    if step == "shard":
        return subprocess.run(shard_add_command(), cwd=ROOT, check=False).returncode
    client = migrate.client()
    try:
        moved = replicate_batch_log(client)
    finally:
        client.close()
    print(f"ci_content_tier: {TABLE} {'moved to two replicas' if moved else 'is replicated'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
