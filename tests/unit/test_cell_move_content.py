"""The content leg of an org's move between cells (`server/cli/cell_move_content.py`), on
fakes of both cells' Postgres and of the content shards' `placement` rows."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
from typing import Any

import pytest

from server.cli import cell_move, cell_move_content
from server.core import content_directory, content_placement, leases, pg_generations
from server.core.content_directory import Shard
from server.core.content_placement import Placed
from server.settings import settings

ORG = "acme"
ORG_ID = (1 << 48) | 7
POOLED = (1 << 48) | 1  # registered at both cells under this id
LOCAL = (1 << 48) | 2  # registered at C1 alone
DEDICATED = (1 << 48) | 3
SEND_BOUND = 80.0


def _shard(shard: int, kind: str = "pooled", org: str = "", warehouse: str = "pool") -> dict:
    return {
        "shard": shard,
        "kind": kind,
        "org": org,
        "warehouse": warehouse,
        "database": f"db{shard & 0xFF}",
        "state": "active",
        "target_bytes": 10,
    }


def _namespace(name: str, ns_id: int, shard: int, state: str = "active", generation: int = 4):
    return {
        "namespace": name,
        "ns_id": ns_id,
        "shard": [{"first": 0, "last": 0, "shard": shard}],
        "target": [],
        "state": state,
        "generation": generation,
        "writer_buckets": 1,
        "models": ["m"],
        "retired": [],
    }


@dataclass
class _Pg:
    """One cell's Postgres, answering the content leg's statements from its rows."""

    org_id: int | None = ORG_ID
    namespaces: list[dict] = field(default_factory=list)
    shards: list[dict] = field(default_factory=list)
    warehouses: list[dict] = field(default_factory=list)
    moves: list[dict] = field(default_factory=list)
    restores: list[dict] = field(default_factory=list)
    leases: list[dict] = field(default_factory=list)
    executed: list[tuple[str, tuple]] = field(default_factory=list)

    def transaction(self) -> contextlib.AbstractAsyncContextManager[None]:
        return contextlib.nullcontext()

    async def fetchval(self, sql: str, *args: Any) -> Any:
        assert "FROM loom.content_orgs" in sql, sql
        return self.org_id

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        if sql.startswith("DELETE FROM loom.content_shards"):
            gone = [s for s in self.shards if s["org"] == args[0]]
            self.shards = [s for s in self.shards if s["org"] != args[0]]
            self.executed.append((sql, args))
            return gone
        if sql.startswith("UPDATE loom.content_namespaces"):
            self.executed.append((sql, args))
            return self.namespaces
        if "FROM loom.content_namespaces" in sql:
            return self.namespaces
        if "FROM loom.content_shards WHERE org = $1" in sql:
            return [s for s in self.shards if s["org"] == args[0]]
        if "FROM loom.content_shards" in sql:
            return self.shards
        if "FROM loom.content_warehouses" in sql:
            return self.warehouses
        if "FROM loom.content_moves" in sql:
            return self.moves
        if "FROM loom.content_restores" in sql:
            return self.restores
        if "FROM loom.leases" in sql:
            assert args == (f"content-writer:{ORG_ID}:",)
            return self.leases
        raise AssertionError(sql)

    async def execute(self, sql: str, *args: Any) -> str:
        self.executed.append((sql, args))
        return "DELETE 1"


@dataclass
class _Cells:
    source_pg: _Pg
    target_pg: _Pg


@pytest.fixture
def placed(monkeypatch: pytest.MonkeyPatch) -> dict[int, dict[int, Placed]]:
    """Each shard's latest `placement` row of each ns_id, by shard id."""
    rows: dict[int, dict[int, Placed]] = {}

    async def writer_on(conn: Any, shard: Shard) -> int:
        return shard.shard

    async def read(c: int, org_id: int, ns_ids: list[int]) -> dict[int, Placed]:
        return {n: p for n, p in rows.get(c, {}).items() if n in ns_ids}

    async def insert(c: int, found: list[Placed]) -> None:
        for p in found:
            rows.setdefault(c, {})[p.ns_id] = p

    monkeypatch.setattr(content_directory, "writer_on", writer_on)
    monkeypatch.setattr(content_placement, "rows", read)
    monkeypatch.setattr(content_placement, "insert", insert)
    monkeypatch.setattr(settings, "cell_number", 2)
    monkeypatch.setattr(cell_move_content.rmt_carry, "send_bound_s", lambda: SEND_BOUND)
    return rows


def _c1(**kw: Any) -> _Pg:
    shards = [_shard(POOLED), _shard(LOCAL), _shard(DEDICATED, "dedicated", ORG, "acme-1")]
    return _Pg(shards=shards, **kw)


def _c2(**kw: Any) -> _Pg:
    return _Pg(shards=[_shard(POOLED)], **kw)


# -- blockers -------------------------------------------------------------------------------


async def test_namespaces_on_shards_both_cells_hold_move(placed: Any) -> None:
    c1 = _c1(namespaces=[_namespace("docs", 11, POOLED), _namespace("big", 12, DEDICATED)])
    assert await cell_move_content.blockers(_Cells(c1, _c2()), ORG) == []


async def test_a_namespace_on_a_shard_only_c1_holds_names_both_ways_out(placed: Any) -> None:
    c1 = _c1(namespaces=[_namespace("docs", 11, LOCAL)])
    [found] = await cell_move_content.blockers(_Cells(c1, _c2()), ORG)
    assert f"pooled shard {LOCAL}" in found and "`loom content move`" in found
    assert f"--shard {LOCAL}" in found


async def test_a_pooled_shard_c2_holds_as_another_database_stops_the_move(placed: Any) -> None:
    c2 = _c2()
    c2.shards[0]["database"] = "elsewhere"
    c1 = _c1(namespaces=[_namespace("docs", 11, POOLED)])
    [found] = await cell_move_content.blockers(_Cells(c1, c2), ORG)
    assert f"pooled shard {POOLED}" in found


async def test_unfinished_content_work_stops_the_move(placed: Any) -> None:
    c1 = _c1(
        namespaces=[_namespace("docs", 11, POOLED, state="moving")],
        moves=[{"namespace": "docs"}],
        restores=[{"org": "", "shard": DEDICATED}],
    )
    found = await cell_move_content.blockers(_Cells(c1, _c2()), ORG)
    assert found == [
        f"content namespace {ORG}/docs is moving: it moves once that ends",
        f"content namespace {ORG}/docs has a namespace move that has not ended",
        f"content shard {DEDICATED} has a restore of the shard that has not ended",
    ]


async def test_a_dedicated_shards_id_or_warehouse_taken_at_c2_stops_the_move(
    placed: Any,
) -> None:
    c2 = _c2()
    c2.shards += [_shard(DEDICATED, warehouse="other"), _shard(9, warehouse="acme-1")]
    found = await cell_move_content.blockers(_Cells(_c1(), c2), ORG)
    assert found == [
        f"content shard {DEDICATED} of {ORG!r} is another shard here",
        f"content warehouse 'acme-1' of {ORG!r} holds other shards here",
    ]
    # Registered at C2 as C1 holds it, ahead of the switch: the switch keeps that row.
    c2.shards[1:] = [_shard(DEDICATED, "dedicated", ORG, "acme-1")]
    assert await cell_move_content.blockers(_Cells(_c1(), c2), ORG) == []


# -- writers --------------------------------------------------------------------------------


async def test_the_writers_a_run_waits_for_are_the_live_and_lately_expired_rows(
    placed: Any,
) -> None:
    c1 = _c1(
        leases=[
            {"name": "live", "holder": "pod-1", "expired_s": -10.0},
            {"name": "sending", "holder": "pod-2", "expired_s": SEND_BOUND - 1},
            {"name": "expired", "holder": "pod-3", "expired_s": SEND_BOUND + 1},
            {"name": "released", "holder": "", "expired_s": 1.0},
        ]
    )
    assert await cell_move_content.writers(c1, ORG) == ["live", "sending"]
    assert await cell_move_content.writers(_Pg(org_id=None), ORG) == []


# -- the switch and the take-over -----------------------------------------------------------


async def test_the_switch_attaches_the_dedicated_shards_and_moves_every_namespace_on(
    placed: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    c1 = _c1(restores=[{"org": "", "run_id": "r", "shard": DEDICATED}])
    c1.warehouses = [{"warehouse": "acme-1", "services": ["w:1", "s:1"]}]
    released: list[list[str]] = []

    async def insert_released(conn: Any, names: list[str]) -> None:
        released.append(names)

    async def bump(conn: Any, org: str, kinds: Any) -> list[str]:
        return [f"{org}:{k}" for k in kinds]

    monkeypatch.setattr(leases, "insert_released", insert_released)
    monkeypatch.setattr(pg_generations, "bump", bump)
    shards, restores = await cell_move_content.attached(_Cells(c1, _c2()), ORG)
    assert shards.shard_ids() == [DEDICATED] and restores == [("", "r", DEDICATED)]

    c2 = _c2(namespaces=[{"ns_id": 11, "writer_buckets": 2}])
    w = content_directory.Writing(c2)
    await cell_move_content.attach(w, ORG, shards, restores)
    statements = [sql.split(" (")[0].split(" SET")[0] for sql, _ in c2.executed]
    assert statements == [
        "INSERT INTO loom.content_warehouses",
        "INSERT INTO loom.content_shards",
        "UPDATE loom.content_namespaces",
        "INSERT INTO loom.content_restores",
    ]
    assert released == [[f"content-writer:{ORG_ID}:11:0", f"content-writer:{ORG_ID}:11:1"]]
    assert w.notices == [":content_registry", f"{ORG}:content_directory"]


async def test_the_take_over_names_this_cell_at_the_new_generation_once(placed: Any) -> None:
    c2 = _c2(namespaces=[_namespace("docs", 11, POOLED, generation=5)])
    placed[POOLED] = {11: Placed(ORG_ID, 11, 4, "active", 1, ORG, "docs")}
    cells = _Cells(_c1(), c2)
    assert await cell_move_content.take_over(cells, ORG) == 1
    assert placed[POOLED][11] == Placed(ORG_ID, 11, 5, "active", 2, ORG, "docs")
    # A re-run finds it done.
    assert await cell_move_content.take_over(cells, ORG) == 0


async def test_a_row_at_the_new_generation_naming_another_place_blocks(placed: Any) -> None:
    c2 = _c2(namespaces=[_namespace("docs", 11, POOLED, generation=5)])
    placed[POOLED] = {11: Placed(ORG_ID, 11, 5, "active", 1, ORG, "docs")}
    with pytest.raises(cell_move.Blocked, match="generation 5"):
        await cell_move_content.take_over(_Cells(_c1(), c2), ORG)


# -- removal --------------------------------------------------------------------------------


async def test_removal_leaves_dropped_rows_then_detaches_the_shards(
    placed: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    c1 = _c1()
    c1.shards.append({**_shard(5), "state": content_directory.REPLACED})
    c2 = _c2(
        namespaces=[_namespace("big", 12, DEDICATED, generation=6), _namespace("docs", 11, POOLED)]
    )
    # The pooled shard already holds the row a namespace move left there.
    placed[POOLED] = {12: Placed(ORG_ID, 12, 3, "dropped", 1, "", "")}
    order: list[str] = []
    sent: list[Any] = []

    async def guard() -> None:
        order.append(f"guard after {sorted(placed)}")

    async def send(notices: list[str], *, conn: Any = None) -> None:
        sent.append((notices, conn))

    async def bump(conn: Any, org: str, kinds: Any) -> list[str]:
        return [f"{org}:{k}" for k in kinds]

    monkeypatch.setattr(pg_generations, "send", send)
    monkeypatch.setattr(pg_generations, "bump", bump)
    assert await cell_move_content.leave(_Cells(c1, c2), ORG, guard) == 1
    assert placed[LOCAL] == {12: Placed(ORG_ID, 12, 6, "dropped", 2, "", "")}
    assert placed[POOLED][12].generation == 3 and 5 not in placed and DEDICATED not in placed
    assert order == [f"guard after {sorted([POOLED, LOCAL])}"]
    deleted = [(sql.split(" WHERE")[0], args) for sql, args in c1.executed]
    assert deleted[0] == ("DELETE FROM loom.content_shards", (ORG,))
    assert deleted[1][0] == "DELETE FROM loom.content_warehouses AS w"
    assert deleted[2] == ("DELETE FROM loom.content_restores", ([DEDICATED],))
    assert deleted[3][1] == (f"content-writer:{ORG_ID}:",)
    assert [s["shard"] for s in c1.shards if s["org"] == ORG] == []
    assert sent == [([":content_registry"], c1)]
    # A re-run writes nothing again and finds no shard to detach.
    assert await cell_move_content.leave(_Cells(c1, c2), ORG, guard) == 0
