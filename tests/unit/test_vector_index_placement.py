"""Which graph table of its class a namespace's index is placed in
(`server/core/vectors/index/placement.py`), through a client that answers the part
counts.

A defect these fail on: a placement in a table with less room than another, a tie that
goes to a later table, a table past the setting offered, a placement in a table a live
process below the migration does not know or a build held while one is live, a slot
written before every process knows the tables or for a class of one table, a managed
service's or an org's share not holding the build, a count read twice in one pass, the
placements of one pass all taking one table, and a fleet gate that names another
migration than the one that creates the tables.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

import pytest

from server.core.vectors.index import budget, placement
from server.core.vectors.index import state as index_state
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.memory.domain.vector_index import MEMORY_INDEX
from server.settings import settings

ROOT = Path(__file__).resolve().parents[2]
TABLES = DOCUMENT_INDEX.tables


class _Parts:
    """Answers each part count from `tables` and `orgs` (by table without its database),
    the ledger's engine and the service's parts; records every statement."""

    def __init__(self, tables: dict[str, int]) -> None:
        self.tables = tables
        self.orgs: dict[str, int] = {}
        self.managed = False
        self.service = 0
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any]:
        p = dict(params or {})
        self.sent.append((sql, p))
        if sql == budget.PARTS:
            return {"parts": self.tables.get(p["table"], 0)}
        if sql == budget.SERVICE_PARTS:
            return {"parts": self.service}
        if sql == budget.LEDGER_ENGINE_SQL:
            return {"engine": "SharedMergeTree" if self.managed else "MergeTree"}
        assert sql.startswith(budget.ORG_PARTS.split("<graph>")[0]), sql
        return {"parts": self.orgs.get(p["table"], 0)}

    def counted(self) -> list[str]:
        return [p["table"] for sql, p in self.sent if sql == budget.PARTS]


@pytest.fixture(autouse=True)
def _fresh() -> Any:
    budget.reset_levels()
    yield
    budget.reset_levels()


def _parts(*counts: int) -> _Parts:
    """Active parts of the first, second, third and fourth table."""
    return _Parts({t.removeprefix("loom."): n for t, n in zip(TABLES, counts, strict=False)})


async def _choose(ch: _Parts, *, ready: bool = True, **kw: Any) -> placement.Placement:
    return await placement.choose(DOCUMENT_INDEX, "acme", fleet_ready=ready, ch=ch, **kw)  # type: ignore[arg-type]


async def test_the_table_with_the_most_room_wins_and_a_tie_goes_to_the_first() -> None:
    assert (await _choose(_parts(900, 40, 300, 40))).table == TABLES[1]
    chosen = await _choose(_parts(10, 10, 10, 10))
    assert chosen.table == TABLES[0] and chosen.limit == ""
    assert chosen.parts == dict.fromkeys(TABLES, 10)


async def test_every_table_at_the_budget_holds_the_build(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "vector_index_part_budget", 100)
    held = await _choose(_parts(100, 120, 100, 100))
    assert (held.table, held.limit) == (None, "vector_index_part_budget")
    assert held.parts == {TABLES[0]: 100, TABLES[1]: 120, TABLES[2]: 100, TABLES[3]: 100}
    assert (await _choose(_parts(100, 120, 99, 100))).table == TABLES[2]


async def test_a_managed_service_holds_the_build_at_four_budgets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "vector_index_part_budget", 100)
    ch = _parts(0, 0, 0, 0)
    ch.managed, ch.service = True, 400
    held = await _choose(ch)
    assert (held.table, held.limit, held.service_parts) == (None, "vector_index_part_budget", 400)
    ch.service = 399
    chosen = await _choose(ch)
    assert (chosen.table, chosen.service_parts) == (TABLES[0], None)
    # Every table at the budget holds it under the same setting, the service not named.
    ch.tables = dict.fromkeys(ch.tables, 100)
    assert (await _choose(ch)).service_parts is None
    # Another deployment never reads the service's parts.
    budget.reset_levels()
    plain = _parts(0, 0, 0, 0)
    await _choose(plain)
    assert [sql for sql, _ in plain.sent if sql == budget.SERVICE_PARTS] == []


async def test_an_orgs_share_holds_it_in_every_table_where_it_holds_that_share(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Below 1, the org's partitions may hold that share of the budget in a table; the
    org at it in every table with room is held under the share's own name, and another
    org is placed."""
    monkeypatch.setattr(settings, "vector_index_part_budget", 1_000)
    monkeypatch.setattr(settings, "vector_index_parts_per_org_max", 0.5)
    ch = _parts(10, 20, 30, 1_000)
    ch.orgs = {"chunk_vectors": 500, "chunk_vectors_2": 700, "chunk_vectors_3": 500}
    held = await _choose(ch)
    assert (held.table, held.limit) == (None, "vector_index_parts_per_org_max")
    ch.orgs["chunk_vectors_3"] = 499
    assert (await _choose(ch)).table == TABLES[2]
    # At 1 no org's parts are read.
    monkeypatch.setattr(settings, "vector_index_parts_per_org_max", 1.0)
    full = _parts(10, 20, 30, 40)
    await _choose(full)
    assert all(sql in (budget.PARTS, budget.LEDGER_ENGINE_SQL) for sql, _ in full.sent)


async def test_the_setting_offers_the_first_tables_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "vector_index_tables_per_class", 2)
    ch = _parts(30, 20, 0, 0)
    assert (await _choose(ch)).table == TABLES[1]
    assert ch.counted() == ["chunk_vectors", "chunk_vectors_2"]
    assert placement.offered(DOCUMENT_INDEX) == TABLES[:2]


async def test_below_the_migration_the_first_table_takes_every_build_with_no_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While a process below the migration is live a build goes to the first table, at
    the budget too, and no count is read: such a process holds no build for the part
    budget, and would begin a held one at once."""
    monkeypatch.setattr(settings, "vector_index_part_budget", 100)
    ch = _parts(100, 0, 0, 0)
    ch.managed, ch.service = True, 400
    chosen = await _choose(ch, ready=False)
    assert (chosen.table, chosen.limit, chosen.parts) == (TABLES[0], "", {})
    assert ch.sent == []


async def test_a_class_with_one_graph_table_is_placed_there_with_no_read() -> None:
    ch = _parts()
    chosen = await placement.choose(MEMORY_INDEX, "acme", fleet_ready=True, ch=ch)  # type: ignore[arg-type]
    assert chosen.table == MEMORY_INDEX.index_table and ch.sent == []


async def test_the_counts_a_caller_keeps_are_read_once_and_count_its_placements() -> None:
    """One caller's counts are read once, the service's too on a managed service, and
    each placement it records counts the partition it adds: the placements of one pass
    spread over the tables with room."""
    ch = _parts(5, 5, 7, 8)
    ch.managed = True
    counted = placement.Counted()
    placed = []
    for _ in range(3):
        table = (await _choose(ch, counted=counted)).table
        assert table is not None
        counted.placed(table, "acme")
        placed.append(table)
    assert placed == [TABLES[0], TABLES[1], TABLES[0]]
    assert ch.counted() == [
        "chunk_vectors",
        "chunk_vectors_2",
        "chunk_vectors_3",
        "chunk_vectors_4",
    ]
    assert [sql for sql, _ in ch.sent].count(budget.SERVICE_PARTS) == 1
    assert (counted.tables[TABLES[0]], counted.tables[TABLES[1]], counted.service) == (7, 6, 3)


def test_a_placement_counts_its_partition_where_the_count_was_read() -> None:
    counted = placement.Counted(tables={TABLES[1]: 4}, orgs={(TABLES[1], "acme"): 2})
    counted.placed(TABLES[1], "acme")
    counted.placed(TABLES[2], "globex")
    assert counted == placement.Counted(tables={TABLES[1]: 5}, orgs={(TABLES[1], "acme"): 3})


async def test_a_slot_is_written_only_once_every_process_knows_the_tables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    written: list[tuple[str, str, str]] = []

    async def write_graph_slot(spec: Any, org: str, ns: str, table: str, **_: Any) -> None:
        written.append((spec.index_name, ns, table))

    monkeypatch.setattr(index_state, "write_graph_slot", write_graph_slot)
    kw = {"actor": DOCUMENT_INDEX.actor}
    await placement.record(DOCUMENT_INDEX, "acme", "a", TABLES[2], fleet_ready=False, **kw)
    await placement.record(
        MEMORY_INDEX, "acme", "b", MEMORY_INDEX.index_table, fleet_ready=True, **kw
    )
    assert written == []
    await placement.record(DOCUMENT_INDEX, "acme", "c", TABLES[2], fleet_ready=True, **kw)
    assert written == [("chunk_vectors", "c", TABLES[2])]


async def test_a_slot_names_one_of_the_classs_tables() -> None:
    with pytest.raises(ValueError, match="no graph table"):
        await index_state.write_graph_slot(
            DOCUMENT_INDEX, "acme", "docs", "loom.chunks", actor="process:test", ch=_parts()
        )
    with pytest.raises(ValueError, match="derived shadow"):
        await index_state.write_graph_slot(
            DOCUMENT_INDEX, "acme", "docs~derived", TABLES[1], actor="process:test", ch=_parts()
        )


async def test_a_table_counted_near_the_budget_is_logged_once_until_it_falls_back(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The build's counts log a table at 80% of the part budget once, and again only
    after it fell back under; a read of the count alone, as the status makes, logs
    nothing."""
    monkeypatch.setattr(settings, "vector_index_part_budget", 100)
    with caplog.at_level(logging.WARNING, logger=budget.__name__):
        assert await budget.table_parts(DOCUMENT_INDEX, TABLES[0], ch=_parts(95)) == 95  # type: ignore[arg-type]
        budget.note_parts({TABLES[0]: 80, TABLES[1]: 79})
        budget.note_parts({TABLES[0]: 90})
        budget.note_parts({TABLES[0]: 10})
        budget.note_parts({TABLES[0]: 85})
    assert [r.args for r in caplog.records] == [(TABLES[0], 80, 100), (TABLES[0], 85, 100)]


def test_a_slot_value_outside_the_class_reads_as_the_first_table() -> None:
    assert DOCUMENT_INDEX.table_of(TABLES[3]) == TABLES[3]
    assert DOCUMENT_INDEX.table_of("") == DOCUMENT_INDEX.table_of("loom.chunks") == TABLES[0]


def test_the_fleet_gate_names_the_migration_that_creates_the_tables() -> None:
    """`IndexSpec.tables_migration` is the migration that creates every graph table but
    the first, and creates nothing else."""
    (path,) = (ROOT / "schemas" / "migrations").glob(f"{DOCUMENT_INDEX.tables_migration:03d}_*.sql")
    created = re.findall(r"CREATE TABLE IF NOT EXISTS (loom\.\w+)", path.read_text())
    assert tuple(created) == TABLES[1:]
    assert MEMORY_INDEX.tables == (MEMORY_INDEX.index_table,)
