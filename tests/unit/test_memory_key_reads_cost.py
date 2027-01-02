"""What a read of `loom.memory` by an exact key that names no identity reads, in
clickhouse-local with the table as schema.sql has it. The sort key puts agent, user_id
and session_id before the key, so through the sort key such a read narrows to its
namespace and no further. Here the keys differ only in two short numbers, whose 3-grams
every granule holds, so the `memory_key_ngram` index drops no granule either. The
namespace holds 8,000 rows in 250 sessions, each key on one row, in 63 granules of 128
rows.

- `memory_key_ngram` alone narrows nothing: a read that ignores `memory_key_bloom` reads
  every row of the namespace;
- `reads.rows_at_keys` (FINAL, by key), `usage.newest_key_ids` (FINAL, by namespace and
  key, with and without a label condition), `usage.live_memories_by_key` (FINAL, the
  newest live copy) and `private_notes.keys_held` (by key) answer the key's row and, on one
  thread, read at most two of `memory_key_bloom`'s blocks of four granules;
- on a table whose rows were stored before migration 542, the migration issues no mutation
  and builds nothing in the stored part, a part inserted after it has the index, and
  `scripts.ops.materialize_partitions` builds it in the stored part with one mutation; the
  build finds a stored part of one session without the index, whose granules the sort key
  alone would drop for the probe's value, and a stored part that a delete renames between
  the plan's listing of the parts and its probe, and refuses an index its probe cannot
  judge.

A defect these fail on: no index on the exact key, one a FINAL read does not use, or a
build that leaves a stored part without it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from scripts.ops import materialize_partitions as mp
from server.core.label_scope import LabelScope
from server.core.schema import build_check as bc
from server.core.schema.table_rebuild import OK, REFUSED, UNCONFIRMED
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.store import private_notes, reads, usage
from tests.unit.clickhouse_local import CLICKHOUSE, KeptClient, ddl, migration, rows_read, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, NS = "o1", "n1"
ROWS = 8_000
# The table's index_granularity times the bloom filter index's GRANULARITY.
BLOCK = 128 * 4
# Row n's key: unique for n below 97 * 89, with 3-grams every granule holds.
_KEY_SQL = "concat('k_', toString(number % 97), '_', toString(number % 89))"
_INSERT = (
    "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
    " memory_type, value, version)"
    f" SELECT '{ORG}', {{ns:String}}, 'a1', concat('u', toString(intDiv(number, 32) % 30)),"
    f" concat('s', toString(intDiv(number, 32))), {_KEY_SQL}, 'fact', 'v', 1"
    f" FROM numbers({ROWS})"
)
KEY = f"k_{4321 % 97}_{4321 % 89}"


class Measured:
    """A client over the database kept under `path` that keeps the rows each statement
    read, on one thread: a FINAL read on several threads can read more rows for the same
    key."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.read: list[int] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, *, settings: Any = None
    ) -> list[dict[str, Any]]:
        one = {**(settings or {}), "max_threads": 1}
        rows, read = rows_read(sql, params, path=self.path, settings=one)
        self.read.append(read)
        return rows


@pytest.fixture
def ch(tmp_path: Path) -> Measured:
    run([ddl("memory"), _INSERT], "SELECT 1", {"ns": NS}, path=tmp_path)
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
        scope=WHOLE_NAMESPACE,
        agent=None,
        user_id=None,
        session_id=None,
        session_ids=[],
        run_id=None,
        label=label,
        ch=ch,  # type: ignore[arg-type]
    )
    assert [(r["namespace"], r["memory_key"]) for r in rows] == [(NS, KEY)]
    assert ch.read[-1] <= 2 * BLOCK


async def test_the_live_copy_of_a_key_reads_the_blocks_that_hold_it(ch: Measured) -> None:
    rows = await usage.live_memories_by_key(
        ch,  # type: ignore[arg-type]
        ORG,
        NS,
        [KEY],
        scope=WHOLE_NAMESPACE,
    )
    assert [r["memory_key"] for r in rows] == [KEY]
    assert ch.read[-1] <= 2 * BLOCK


async def test_a_held_key_reads_the_blocks_that_hold_it(
    ch: Measured, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(private_notes, "get_client", lambda: ch)
    assert await private_notes.keys_held(ORG, NS, [KEY, "absent"]) == {KEY}
    assert ch.read[-1] <= 2 * BLOCK


INDEX = "memory_key_bloom"
_INDEX_DDL = f"INDEX {INDEX} memory_key TYPE bloom_filter(0.001) GRANULARITY 4"


class Synced(KeptClient):
    """`KeptClient` whose statements return once the mutation they issue is done:
    clickhouse-local stops a running mutation when its process ends."""

    def command(self, stmt: str, parameters: Any = None, settings: Any = None) -> None:
        run(
            ["USE loom", stmt],
            "SELECT 1",
            parameters,
            path=self.path,
            settings={"mutations_sync": 2},
        )


def _stored(path: Path, insert: str) -> None:
    """`loom.memory` as it was before migration 542, holding the rows `insert` writes in
    `NS`, then the migration."""
    stored = ddl("memory").replace(f",\n    {_INDEX_DDL}", "")
    assert _INDEX_DDL in ddl("memory") and INDEX not in stored
    run([stored, insert], "SELECT 1", {"ns": NS}, path=path)
    run(migration("542_memory_key_bloom.sql"), "SELECT 1", path=path)


def _issued(path: Path) -> list[str]:
    """The commands of the mutations the table was given."""
    found = run([], "SELECT command FROM system.mutations WHERE database = 'loom'", path=path)
    return [r["command"] for r in found]


async def test_stored_parts_get_the_index_from_the_out_of_band_build(tmp_path: Path) -> None:
    _stored(tmp_path, _INSERT)
    run([_INSERT], "SELECT 1", {"ns": "n2"}, path=tmp_path)
    ch = Measured(tmp_path)

    async def read(namespace: str) -> int:
        label = LabelScope(targets=(namespace,))
        rows = await reads.rows_at_keys(ORG, namespace, [KEY], label=label, ch=ch)  # type: ignore[arg-type]
        assert [r["memory_key"] for r in rows] == [KEY]
        return ch.read[-1]

    # The migration changes metadata alone: it issues no mutation, the stored part is read
    # whole (some rows of it twice, for the columns this read takes after its filter), and
    # the part inserted after it has the index.
    assert _issued(tmp_path) == []
    assert await read(NS) >= ROWS
    assert await read("n2") <= 2 * BLOCK
    args = ["--table", "memory", "--index", INDEX, "--poll-s", "0"]
    assert mp.main(args, ch=Synced(tmp_path)) == UNCONFIRMED
    assert mp.main([*args, "--yes"], ch=Synced(tmp_path)) == OK
    assert await read(NS) <= 2 * BLOCK
    assert await read("n2") <= 2 * BLOCK
    # One mutation for the partition; the rerun finds every part built and issues nothing.
    assert mp.main([*args, "--yes"], ch=Synced(tmp_path)) == OK
    [build] = _issued(tmp_path)
    assert f"MATERIALIZE INDEX {INDEX} IN PARTITION ID" in build


# One identity: the sort key orders the part by key alone, so with the primary key on, a
# probe's value, which sorts outside every key, would leave no granule for the bloom filter.
_ONE_SESSION = (
    "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
    " memory_type, value, version)"
    f" SELECT '{ORG}', {{ns:String}}, 'a1', 'u1', 's1', {_KEY_SQL}, 'fact', 'v', 1"
    f" FROM numbers({ROWS})"
)


def test_a_stored_part_of_one_session_is_found_without_the_index(tmp_path: Path) -> None:
    _stored(tmp_path, _ONE_SESSION)
    args = ["--table", "memory", "--index", INDEX, "--poll-s", "0"]
    assert mp.main(args, ch=Synced(tmp_path)) == UNCONFIRMED
    assert mp.main([*args, "--yes"], ch=Synced(tmp_path)) == OK
    [build] = _issued(tmp_path)
    assert f"MATERIALIZE INDEX {INDEX} IN PARTITION ID" in build
    assert mp.main(args, ch=Synced(tmp_path)) == OK


class Erased(Synced):
    """`Synced` that deletes the key's row, as an erasure step does, right after the build
    first lists the parts: the delete renames the stored part and builds no index into it."""

    listed = False

    def query(self, sql: str, parameters: Any = None, settings: Any = None) -> Any:
        found = super().query(sql, parameters, settings)
        if sql == bc.PART_NAMES_SQL and not self.listed:
            self.listed = True
            self.command(f"DELETE FROM loom.memory WHERE memory_key = '{KEY}'")
        return found


def test_a_stored_part_a_delete_renames_while_the_plan_probes_is_found_without_the_index(
    tmp_path: Path,
) -> None:
    _stored(tmp_path, _INSERT)
    args = ["--table", "memory", "--index", INDEX, "--poll-s", "0"]
    assert mp.main(args, ch=Erased(tmp_path)) == UNCONFIRMED
    [delete] = _issued(tmp_path)
    assert "_row_exists" in delete
    assert mp.main([*args, "--yes"], ch=Synced(tmp_path)) == OK
    assert mp.main(args, ch=Synced(tmp_path)) == OK


@pytest.mark.parametrize("index", ["memory_key_ngram", "entities_skip"])
def test_the_build_refuses_an_index_it_cannot_probe(tmp_path: Path, index: str) -> None:
    # An n-gram filter, and a bloom filter on an array, which a probe by value misjudges.
    run([ddl("memory")], "SELECT 1", path=tmp_path)
    assert mp.main(["--table", "memory", "--index", index], ch=KeptClient(tmp_path)) == REFUSED
