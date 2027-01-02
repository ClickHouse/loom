#!/usr/bin/env python3
"""Move the cell's content batch log to two replicas before the first Postgres-mode server
with a writer listener starts (docs/development/testing.md#the-content-tier).

Usage: python dev/ci_content_tier.py
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from server.core import ch_names, pg  # noqa: E402
from server.core.schema import migrate  # noqa: E402
from server.knowledge.store.batch_logs import TABLE  # noqa: E402

if TYPE_CHECKING:
    from clickhouse_connect.driver.client import Client


def replicated_engine(engine_full: str, path: str, replica: str) -> str:
    """The `engine_full` of a MergeTree table as the engine of replica `replica` at Keeper
    path `path`, with the same keys, TTL and settings."""
    clauses = engine_full.removeprefix("MergeTree").removeprefix("()")
    if clauses == engine_full or clauses[:1] not in ("", " "):
        raise ValueError(f"not a MergeTree engine: {engine_full}")
    return f"ReplicatedMergeTree('{path}', '{replica}'){clauses}"


def replicate_batch_log(client: Client) -> bool:
    """Move the batch log to two replicas, keeping its rows; False when it is replicated
    already. The second replica lives in database `<database>_batch_log_replica`."""
    db, name = ch_names.split_table(TABLE)
    table = f"{ch_names.quote(db)}.{name}"
    new = f"{table}_replicated"
    rows = client.query(
        "SELECT engine, engine_full FROM system.tables "
        "WHERE database = {db:String} AND name = {name:String}",
        parameters={"db": db, "name": name},
    ).result_rows
    if not rows:
        raise SystemExit(f"ci_content_tier: {TABLE} does not exist: run `loom migrate` first")
    engine, engine_full = str(rows[0][0]), str(rows[0][1])
    if engine.startswith(("Replicated", "Shared")):
        # The table before the swap, if a run stopped right after it.
        client.command(f"DROP TABLE IF EXISTS {new} SYNC")
        return False
    # A path of its own, so no replica an earlier run left can join it.
    path = f"/clickhouse/tables/{db}_content_batch_logs/{uuid.uuid4().hex}"
    replica_db = ch_names.quote(f"{db}_batch_log_replica")
    for statement in (
        f"DROP DATABASE IF EXISTS {replica_db} SYNC",
        f"DROP TABLE IF EXISTS {new} SYNC",
        f"CREATE TABLE {new} AS {table} ENGINE = {replicated_engine(engine_full, path, 'r1')}",
        f"INSERT INTO {new} SELECT * FROM {table}",
        f"CREATE DATABASE {replica_db}",
        f"CREATE TABLE {replica_db}.{name} AS {new} "
        f"ENGINE = {replicated_engine(engine_full, path, 'r2')}",
        f"SYSTEM SYNC REPLICA {replica_db}.{name}",
        # The swap comes last: a run stopped before it leaves a MergeTree table, which a
        # run again moves from the start.
        f"EXCHANGE TABLES {table} AND {new}",
        f"DROP TABLE {new} SYNC",
    ):
        client.command(statement)
    return True


def main() -> int:
    if not pg.enabled():
        print("ci_content_tier: needs LOOM_STORAGE_AUTHORITY=postgres", file=sys.stderr)
        return 2
    client = migrate.client()
    try:
        moved = replicate_batch_log(client)
    finally:
        client.close()
    print(f"ci_content_tier: {TABLE} {'moved to two replicas' if moved else 'is replicated'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
