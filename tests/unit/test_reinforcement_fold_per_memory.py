"""The usage fold keeps a row for each memory it folds, so a fold of one memory never
replaces another's, on clickhouse-local against the table's own definition.

A key the writer holds in two sessions is two memories under one agent, user and key. A
reader scoped to one session is served one copy and not the other. When the fold's table
keeps one row an identity, the copy folded last replaces the other's row, so the served
copy's rank would tell whether the hidden copy was used since."""

from __future__ import annotations

import shutil
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from scripts.ops import table_rebuild as tool
from server.core.paths import MIGRATIONS_DIR
from server.memory.app import reinforcement as R
from server.memory.store.reads import Hold, hold_key
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, KeptClient, ddl, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, NS = "o", "n"
NOW = datetime(2026, 9, 16)
# The key `k` in the reader's session and in another, and the key `j` in the reader's.
SEEN = "6b47c9b7-0000-0000-0000-000000000001"
HIDDEN = "6b47c9b7-0000-0000-0000-000000000002"
OTHER = "6b47c9b7-0000-0000-0000-000000000003"

TABLE_KEY = "ORDER BY (org, namespace, agent, user_id, memory_key, memory_id)"
# The table on the key the builds before migration 533 declare, as an install that has not
# run the rebuild keeps it.
IDENTITY_KEY = "ORDER BY (org, namespace, agent, user_id, memory_key)"
# The lookup the build before this one sends: the newest row of each identity.
IDENTITY_LOOKUP = """
SELECT agent, user_id, memory_key,
       argMax(reinforcement_count, version) AS reinforcement_count,
       argMax(last_reinforced_at, version) AS last_reinforced_at,
       toString(argMax(memory_id, version)) AS mid
FROM loom.{table}
WHERE org = {org:String} AND namespace = {ns:String} AND memory_key IN {keys:Array(String)}
GROUP BY agent, user_id, memory_key
"""


def _identity_keyed(name: str = "memory_reinforcement", settings: str = "") -> str:
    """The table's statement on the identity key, as `loom.<name>`, with `settings` first."""
    sql = ddl("memory_reinforcement")
    assert TABLE_KEY in sql and "SETTINGS " in sql
    sql = sql.replace(TABLE_KEY, IDENTITY_KEY).replace("SETTINGS ", f"SETTINGS {settings}", 1)
    return sql.replace("loom.memory_reinforcement", f"loom.{name}", 1)


@pytest.fixture
def kept(tmp_path: Path) -> KeptCH:
    return KeptCH(tmp_path, ddl("memory_reinforcement"))


async def _fold(kept: KeptCH, key: str, memory_id: str, count: int, version: int) -> None:
    """One row as the fold writes it (`usage_fold._fold_reinforcement_rows`)."""
    await R.insert_reinforcement_rows(
        [
            R.build_reinforcement_row(
                org=ORG,
                namespace=NS,
                agent="a",
                user_id="u",
                memory_key=key,
                memory_id=memory_id,
                reinforcement_count=count,
                last_reinforced_at=NOW - timedelta(days=1),
                version=version,
            )
        ],
        ch=kept,
    )


def _row(key: str, session: str) -> dict[str, Any]:
    return {
        "namespace": NS,
        "agent": "a",
        "user_id": "u",
        "session_id": session,
        "memory_key": key,
        "reinforcement_base": 1,
        "created_at": NOW - timedelta(days=30),
        "rank_score": 0.5,
        "reinforcement_sql": 0.0,
    }


async def _ranked(kept: KeptCH) -> tuple[list[int], list[tuple[str, float]]]:
    """The reader's rows of session `s1`, `k` and `j`, as the fact leg ranks them: each
    row's folded count and the rows best first with their scores."""
    rows = [_row("k", "s1"), _row("j", "s1")]
    holds = {
        hold_key(rows[0]): Hold(pinned=False, held=False, memory_id=SEEN),
        hold_key(rows[1]): Hold(pinned=False, held=False, memory_id=OTHER),
    }
    folded = await R.fetch_reinforcement(kept, org=ORG, namespace=NS, memory_keys=["k", "j"])
    counts = [p.n for p in R._plan_rows(rows, folded, holds)]
    R.apply_folded_reinforcement(
        rows, folded, weight=0.15, half_life_days=90.0, holds=holds, now=NOW
    )
    order = sorted(rows, key=lambda r: -float(r["rank_score"]))
    return counts, [(str(r["memory_key"]), round(float(r["rank_score"]), 9)) for r in order]


async def test_a_served_rows_rank_does_not_move_with_a_hidden_copys_fold(
    kept: KeptCH,
) -> None:
    """The fold wrote 50 for the reader's copy of `k` and 5 for `j`, then 3 for the copy
    of `k` in session `s2`, which the reader is not served. Fails when the reader's copy
    loses its own 50 once the hidden copy is folded after it: its count falls to its
    write's 1 and it ranks below `j`, so its rank tells that the hidden copy was used."""
    await _fold(kept, "k", SEEN, 50, version=1)
    await _fold(kept, "j", OTHER, 5, version=2)
    before = await _ranked(kept)
    assert before[0] == [50, 5]
    await _fold(kept, "k", HIDDEN, 3, version=3)
    assert await _ranked(kept) == before
    # And once the table's parts have merged.
    await kept.execute("OPTIMIZE TABLE loom.memory_reinforcement FINAL")
    assert await _ranked(kept) == before


async def test_the_build_before_reads_the_newest_row_of_each_identity_as_before(
    kept: KeptCH,
) -> None:
    """While both builds serve, the build before this one groups the per-memory table by
    identity. It reads the row the identity key keeps, the newest, before and after the
    parts merge: it ranks as it did on the table it declares."""
    kept.create(_identity_keyed("memory_reinforcement_identity"))
    for version, (key, memory_id, count) in enumerate(
        (("k", SEEN, 50), ("j", OTHER, 5), ("k", HIDDEN, 3)), start=1
    ):
        await _fold(kept, key, memory_id, count, version)
        await kept.execute(
            "INSERT INTO loom.memory_reinforcement_identity SELECT * "
            f"FROM loom.memory_reinforcement WHERE version = {version}"
        )

    async def read(table: str) -> list[tuple[str, int, str]]:
        sql = IDENTITY_LOOKUP.replace("{table}", table)
        rows = await kept.query_all(sql, {"org": ORG, "ns": NS, "keys": ["j", "k"]})
        return sorted((r["memory_key"], int(r["reinforcement_count"]), r["mid"]) for r in rows)

    newest = [("j", 5, OTHER), ("k", 3, HIDDEN)]
    for merged in (False, True):
        if merged:
            for table in ("memory_reinforcement", "memory_reinforcement_identity"):
                await kept.execute(f"OPTIMIZE TABLE loom.{table} FINAL")
        assert await read("memory_reinforcement_identity") == newest
        assert await read("memory_reinforcement") == newest


async def test_the_rebuild_keeps_an_unmerged_row_of_each_memory(tmp_path: Path) -> None:
    """The operator's rebuild of a table on the identity key, whose parts have not merged:
    it copies every row without `FINAL`, so a memory whose row a later fold of another
    memory replaced but the merge has not dropped keeps it as its own row, here 50 beside
    the newer 3. The dropped rollback copy leaves the live table alone."""
    migrations, data = tmp_path / "migrations", tmp_path / "ch"
    migrations.mkdir()
    shutil.copy(MIGRATIONS_DIR / "533_reinforcement_per_memory.sql", migrations)
    unmerged = "max_bytes_to_merge_at_max_space_in_pool = 1, "
    columns = "(org, namespace, agent, user_id, memory_key, memory_id, reinforcement_count)"
    folds = [f"('{ORG}', '{NS}', 'a', 'u', 'k', '{m}', {n})" for m, n in ((SEEN, 50), (HIDDEN, 3))]
    run(
        [
            _identity_keyed(settings=unmerged),
            *(f"INSERT INTO loom.memory_reinforcement {columns} VALUES {f}" for f in folds),
        ],
        "SELECT 1",
        path=data,
    )
    ch = KeptClient(data)
    argv = ["--table", "memory_reinforcement", "--settle-s", "0", "--migrations-dir"]
    assert tool.main([*argv, str(migrations), "--yes"], ch=ch) == tool.OK
    assert tool.main([*argv, str(migrations), "--drop-pre-rebuild", "--yes"], ch=ch) == tool.OK
    tables = ch.query("SELECT name FROM system.tables WHERE database = 'loom'").result_rows
    assert tables == [("memory_reinforcement",)]
    kept = KeptCH(data)
    folded = await R.fetch_reinforcement(kept, org=ORG, namespace=NS, memory_keys=["k"])
    assert {k: f.score for k, f in folded.items()} == {
        ("a", "u", "k", SEEN): 50,
        ("a", "u", "k", HIDDEN): 3,
    }
