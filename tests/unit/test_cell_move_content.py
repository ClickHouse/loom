"""The content leg of an org's move between cells (`server/cli/cell_move_content.py`), on
fakes of both cells' Postgres, of the old cell's batch logs, of the content shards'
`placement` rows and of the backups at each cell's destination."""

from __future__ import annotations

import contextlib
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import cell_move, cell_move_content, cell_move_copy
from server.core import content_directory, content_placement, leases, pg_generations
from server.core.content_directory import Shard
from server.core.content_placement import Placed
from server.knowledge.app import content_backups
from server.settings import settings

ORG = "acme"
ORG_ID = (1 << 48) | 7
POOLED = (1 << 48) | 1  # registered at both cells under this id
LOCAL = (1 << 48) | 2  # registered at C1 alone
DEDICATED = (1 << 48) | 3
OLD = (1 << 48) | 4  # a dedicated shard a whole shard's restore at C1 replaced
SEND_BOUND = 80.0
THE = cell_move_copy.Move("m" * 32, "o" * 32, ORG)
URL = "https://c1.s3.us-east-1.amazonaws.com/backups"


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
    clouds: list[str] = field(default_factory=list)
    writer_replicas: dict[str, int] = field(default_factory=dict)
    orgs: list[dict] = field(default_factory=list)
    moves: list[dict] = field(default_factory=list)
    flips: list[dict] = field(default_factory=list)
    restores: list[dict] = field(default_factory=list)
    leases: list[dict] = field(default_factory=list)
    live_backup_leases: int = 0
    executed: list[tuple[str, tuple]] = field(default_factory=list)

    def transaction(self) -> contextlib.AbstractAsyncContextManager[None]:
        return contextlib.nullcontext()

    def _warehouses(self) -> list[dict]:
        return [
            {
                "warehouse": w,
                "services": [f"{w}-writer:9440", f"{w}-search:9440"],
                "search_replicas_min": 1,
                "search_replicas_max": 1,
                "cloud_service": f"svc-{w}" if w in self.clouds else "",
                "writer_replicas": self.writer_replicas.get(w, 1),
            }
            for w in sorted({s["warehouse"] for s in self.shards})
        ]

    async def fetchval(self, sql: str, *args: Any) -> Any:
        if "FROM loom.leases" in sql:
            [[name]] = args
            assert name.startswith("content-backup:")
            return self.live_backup_leases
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
        if "FROM loom.content_shards" in sql:
            return self.shards
        if "FROM loom.content_warehouses" in sql:
            return self._warehouses()
        if "FROM loom.content_orgs" in sql:
            return [r for r in self.orgs if r["org_id"] == args[0] and r["org"] != args[1]]
        if "flipped_at IS NOT NULL" in sql:
            return self.flips
        if "FROM loom.content_moves" in sql:
            return self.moves
        if "FROM loom.content_restores WHERE step <> 'done'" in sql:
            return [r for r in self.restores if r["step"] != "done"]
        if "FROM loom.content_restores WHERE org = ''" in sql:
            [ids] = args
            return [
                r
                for r in self.restores
                if r["org"] == "" and r["step"] == "done" and {r["shard"], r["target"]} & {*ids}
            ]
        if "FROM loom.content_restores" in sql:
            return self.restores
        if "FROM loom.leases" in sql:
            assert args == (f"content-writer:{ORG_ID}:",)
            return self.leases
        raise AssertionError(sql)

    async def execute(self, sql: str, *args: Any) -> str:
        self.executed.append((sql, args))
        if sql.startswith("UPDATE loom.content_shards SET state"):
            for s in self.shards:
                if s["shard"] == args[0]:
                    s["state"] = args[1]
        return "DELETE 1"


def _source(url: str = URL) -> SimpleNamespace:
    """C1's settings as a move reads them."""
    return SimpleNamespace(
        content_backup_destination=url,
        cell_number=1,
        acl_watermark_max_stale_seconds=0.0,
        ch_database="loom_c1",
    )


@dataclass
class _Ch:
    """C1's ClickHouse: how many of its batch log rows of each content org id name no org,
    and when the newest was written."""

    unnamed: dict[int, tuple[int, datetime]] = field(default_factory=dict)

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
        assert "FROM loom_c1.content_batch_logs WHERE org_id = {org_id:UInt64} AND org = ''" in sql
        n, newest = self.unnamed.get(params["org_id"], (0, datetime(1970, 1, 1)))
        return {"n": n, "newest": newest}


@dataclass
class _Cells:
    source_pg: _Pg
    target_pg: _Pg
    source: SimpleNamespace = field(default_factory=_source)
    source_ch: _Ch = field(default_factory=_Ch)


@dataclass
class _Backups:
    """Each cell's backups: the shards this cell has a complete backup of and since when,
    C1's backups of a shard forgotten, and the shards whose service takes one into C1's
    directory."""

    complete: dict[int, datetime] = field(default_factory=dict)
    forgotten: list[tuple[str, int, int]] = field(default_factory=list)
    taking: set[int] = field(default_factory=set)
    since: dict[int, datetime | None] = field(default_factory=dict)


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

    async def bump(conn: Any, org: str, kinds: Any) -> list[str]:
        return [f"{org}:{k}" for k in kinds]

    monkeypatch.setattr(content_directory, "writer_on", writer_on)
    monkeypatch.setattr(content_placement, "rows", read)
    monkeypatch.setattr(content_placement, "insert", insert)
    monkeypatch.setattr(pg_generations, "bump", bump)
    monkeypatch.setattr(settings, "cell_number", 2)
    monkeypatch.setattr(cell_move_content.rmt_carry, "send_bound_s", lambda: SEND_BOUND)
    return rows


@pytest.fixture
def backups(monkeypatch: pytest.MonkeyPatch) -> _Backups:
    found = _Backups()

    async def backed_up_since(shard: int, since: datetime | None) -> bool:
        found.since[shard] = since
        at = found.complete.get(shard)
        return at is not None and (since is None or at > since)

    async def forget_cell(url: str, cell: int, shard: int) -> int:
        found.forgotten.append((url, cell, shard))
        return 1

    async def taking(c: int, url: str, cell: int, shard: int) -> bool:
        assert (url, cell) == (URL, 1)
        return shard in found.taking

    monkeypatch.setattr(content_backups, "backed_up_since", backed_up_since)
    monkeypatch.setattr(content_backups, "forget_cell", forget_cell)
    monkeypatch.setattr(content_backups, "taking", taking)
    return found


def _c1(**kw: Any) -> _Pg:
    shards = [_shard(POOLED), _shard(LOCAL), _shard(DEDICATED, "dedicated", ORG, "acme-1")]
    return _Pg(shards=shards, **kw)


def _c2(**kw: Any) -> _Pg:
    """C2, holding the pooled shard and, registered ahead of `plan`, the dedicated one."""
    return _Pg(shards=[_shard(POOLED), _shard(DEDICATED, "dedicated", ORG, "acme-1")], **kw)


def _backed_up(backups: _Backups, *shards: int) -> None:
    for shard in shards:
        backups.complete[shard] = datetime(2026, 1, 2, tzinfo=UTC)


# -- blockers -------------------------------------------------------------------------------


async def test_namespaces_on_shards_both_cells_hold_and_back_up_move(
    placed: Any, backups: _Backups
) -> None:
    _backed_up(backups, POOLED, DEDICATED)
    c1 = _c1(namespaces=[_namespace("docs", 11, POOLED), _namespace("big", 12, DEDICATED)])
    assert await cell_move_content.blockers(_Cells(c1, _c2()), ORG) == []
    assert backups.since == {POOLED: None, DEDICATED: None}


async def test_a_shard_c2_does_not_hold_names_how_to_register_it(
    placed: Any, backups: _Backups
) -> None:
    """Every shard the org's namespaces sit on and each of its dedicated shards, one with
    no namespace included, at C1's target size, with the services C1 holds for a warehouse
    C2 has not registered, which `loom content shard add` needs then."""
    c1 = _c1(
        namespaces=[_namespace("docs", 11, LOCAL)],
        clouds=["acme-1"],
        writer_replicas={"acme-1": 2},
    )
    c1.shards[2]["target_bytes"] = 20
    pooled, dedicated = await cell_move_content.blockers(_Cells(c1, _Pg()), ORG)
    assert f"content shard {LOCAL} of {ORG!r} (namespaces docs) is not registered" in pooled
    assert (
        "`loom content shard add --warehouse pool --database db2 --writer pool-writer:9440 "
        f"--search pool-search:9440 --target-bytes 10 --shard {LOCAL} --apply`, or"
    ) in pooled
    assert "`loom content move`" in pooled
    # The writer replicas C1 records for a warehouse, when more than one, are recorded too.
    assert (
        "`loom content shard add --warehouse acme-1 --database db3 --writer acme-1-writer:9440 "
        f"--search acme-1-search:9440 --cloud-service svc-acme-1 --dedicated --org {ORG} "
        f"--target-bytes 20 --shard {DEDICATED} --apply`, then `loom content warehouse set "
        "--warehouse acme-1 --writer-replicas 2 --apply`"
    ) in dedicated
    # A warehouse C2 holds already takes no services.
    _backed_up(backups, POOLED)
    [pooled, _] = await cell_move_content.blockers(_Cells(c1, _Pg(shards=[_shard(POOLED)])), ORG)
    assert (
        "`loom content shard add --warehouse pool --database db2 --target-bytes 10 "
        f"--shard {LOCAL} --apply`"
    ) in pooled


@pytest.mark.parametrize(
    ("change", "said"),
    [({"database": "elsewhere"}, "is another shard here"), ({"state": "replaced"}, "replaced")],
)
async def test_a_shard_c2_holds_otherwise_or_replaced_stops_the_move(
    placed: Any, backups: _Backups, change: dict, said: str
) -> None:
    """A restore at C2 that replaced the shard leaves it out of C2's passes and backups."""
    _backed_up(backups, POOLED, DEDICATED)
    c2 = _c2()
    c2.shards[0].update(change)
    c1 = _c1(namespaces=[_namespace("docs", 11, POOLED)])
    [found] = await cell_move_content.blockers(_Cells(c1, c2), ORG)
    assert found.startswith(f"content shard {POOLED} of {ORG!r}") and said in found


async def test_unfinished_content_work_stops_the_move(placed: Any, backups: _Backups) -> None:
    _backed_up(backups, POOLED, DEDICATED)
    c1 = _c1(
        namespaces=[_namespace("docs", 11, POOLED, state="moving")],
        moves=[{"namespace": "docs"}],
        restores=[{"org": "", "shard": DEDICATED, "target": 0, "step": "fenced"}],
    )
    found = await cell_move_content.blockers(_Cells(c1, _c2()), ORG)
    assert found == [
        f"content namespace {ORG}/docs is moving: it moves once that ends",
        f"content namespace {ORG}/docs has a namespace move that has not ended",
        f"content shard {DEDICATED} has a restore of the shard that has not ended",
    ]


async def test_a_dedicated_warehouse_c2_holds_other_shards_in_stops_the_move(
    placed: Any, backups: _Backups
) -> None:
    _backed_up(backups, POOLED, DEDICATED)
    c2 = _c2()
    c2.shards.append(_shard(9, warehouse="acme-1"))
    found = await cell_move_content.blockers(_Cells(_c1(), c2), ORG)
    assert found == [f"content warehouse 'acme-1' of {ORG!r} holds other shards here"]


async def test_a_shard_c2_has_no_backup_of_since_the_source_last_restored_it_stops_the_move(
    placed: Any, backups: _Backups
) -> None:
    """A restore at C2 starts from C2's own backups; one started before C1's last restore
    of the shard ended lacks what that restore wrote. A shard whose warehouse C2 backs up
    by its ClickHouse Cloud service needs none here."""
    ended = datetime(2026, 1, 3, tzinfo=UTC)
    _backed_up(backups, POOLED)
    c1 = _c1(
        namespaces=[_namespace("docs", 11, POOLED), _namespace("big", 12, DEDICATED)],
        restores=[{"org": ORG, "shard": POOLED, "target": 0, "step": "done", "ended_at": ended}],
    )
    found = await cell_move_content.blockers(_Cells(c1, _c2()), ORG)
    assert found == [
        f"content shard {POOLED} has no complete backup here since the source's last restore "
        "of it or move of a namespace onto it: run this again once this cell's content "
        "backups have taken one",
        f"content shard {DEDICATED} has no complete backup here: run this again once this "
        "cell's content backups have taken one",
    ]
    assert backups.since == {POOLED: ended, DEDICATED: None}
    backups.complete[POOLED] = ended.replace(hour=1)
    assert await cell_move_content.blockers(_Cells(c1, _c2(clouds=["acme-1"])), ORG) == []


async def test_a_shard_c2_has_no_backup_of_since_a_namespace_move_onto_it_stops_the_move(
    placed: Any, backups: _Backups
) -> None:
    """A namespace C1 moved onto a shard both cells hold waited for a backup at C1 alone:
    C2's newest backup can predate the flip and lack what the move copied. The later of
    C1's last restore of the shard and the newest flip onto it bounds the backup."""
    ended = datetime(2026, 1, 3, tzinfo=UTC)
    hour = timedelta(hours=1)
    c1 = _c1(
        namespaces=[_namespace("docs", 11, POOLED), _namespace("big", 12, DEDICATED)],
        restores=[{"org": ORG, "shard": POOLED, "target": 0, "step": "done", "ended_at": ended}],
        flips=[
            {"target": POOLED, "flipped_at": ended + hour},
            {"target": DEDICATED, "flipped_at": ended - hour},
        ],
    )
    _backed_up(backups, POOLED, DEDICATED)
    backups.complete[POOLED] = ended + hour / 2
    found = await cell_move_content.blockers(_Cells(c1, _c2()), ORG)
    assert found == [
        f"content shard {POOLED} has no complete backup here since the source's last restore "
        "of it or move of a namespace onto it: run this again once this cell's content "
        "backups have taken one",
        f"content shard {DEDICATED} has no complete backup here since the source's last "
        "restore of it or move of a namespace onto it: run this again once this cell's "
        "content backups have taken one",
    ]
    assert backups.since == {POOLED: ended + hour, DEDICATED: ended - hour}
    backups.complete[POOLED] = backups.complete[DEDICATED] = ended + 2 * hour
    assert await cell_move_content.blockers(_Cells(c1, _c2()), ORG) == []


async def test_an_org_id_c2_holds_for_another_org_stops_the_move(
    placed: Any, backups: _Backups
) -> None:
    """A rewound C1 may have issued the org's id to another org, which moved to C2 first."""
    _backed_up(backups, POOLED, DEDICATED)
    c2 = _c2(orgs=[{"org": "globex", "org_id": ORG_ID}, {"org": ORG, "org_id": ORG_ID}])
    found = await cell_move_content.blockers(_Cells(_c1(), c2), ORG)
    assert found == [f"content org id {ORG_ID} of {ORG!r} belongs to org 'globex' here"]


async def test_batch_logs_of_the_org_that_name_no_org_stop_the_move_until_they_expire(
    placed: Any, backups: _Backups
) -> None:
    """Fails when the move runs while C1 holds batch log rows of the org's content id that
    an earlier build wrote with no `org`: the move finds the table's rows by `org` and would
    leave them behind, and a restore at C2 replays them."""
    _backed_up(backups, POOLED, DEDICATED)
    c1 = _c1(namespaces=[_namespace("docs", 11, POOLED)])
    ch = _Ch(unnamed={ORG_ID: (3, datetime(2026, 1, 2, 3, 4, 5)), ORG_ID + 1: (1, datetime.min)})
    [found] = await cell_move_content.blockers(_Cells(c1, _c2(), source_ch=ch), ORG)
    assert found == (
        "content batch logs of 'acme' from before the source cell's upgrade name no org, and "
        "a move leaves them behind: run this again once the logs' 9-day TTL has dropped them "
        "(the newest was written at 2026-01-02T03:04:05.000Z)"
    )
    del ch.unnamed[ORG_ID]
    assert await cell_move_content.blockers(_Cells(c1, _c2(), source_ch=ch), ORG) == []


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


async def test_the_switch_moves_every_namespace_one_generation_on(
    placed: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    released: list[list[str]] = []

    async def insert_released(conn: Any, names: list[str]) -> None:
        released.append(names)

    monkeypatch.setattr(leases, "insert_released", insert_released)
    c2 = _c2(namespaces=[{"ns_id": 11, "writer_buckets": 2}])
    w = content_directory.Writing(c2)
    await content_directory.next_generation(w, ORG)
    assert [sql.split(" SET")[0] for sql, _ in c2.executed] == ["UPDATE loom.content_namespaces"]
    assert released == [[f"content-writer:{ORG_ID}:11:0", f"content-writer:{ORG_ID}:11:1"]]
    assert w.notices == [f"{ORG}:content_directory"]


async def test_the_take_over_names_this_cell_at_the_new_generation_once(placed: Any) -> None:
    c2 = _c2(namespaces=[_namespace("docs", 11, POOLED, generation=5)])
    placed[POOLED] = {11: Placed(ORG_ID, 11, 4, "active", 1, ORG, "docs")}
    cells = _Cells(_c1(), c2)
    assert await cell_move_content.take_over(cells, ORG) == 1
    assert placed[POOLED][11] == Placed(ORG_ID, 11, 5, "active", 2, ORG, "docs")
    # A re-run finds it done.
    assert await cell_move_content.take_over(cells, ORG) == 0


def _whole_run(shard: int, target: int) -> dict:
    t = datetime(2026, 1, 3, tzinfo=UTC)
    return {
        "org": "",
        "run_id": uuid.uuid4(),
        "shard": shard,
        "step": "done",
        "started_at": t,
        "backup": "b",
        "backup_started_at": t,
        "target": target,
        "ended_at": t,
    }


async def test_the_take_over_holds_the_sources_whole_shard_restores_of_the_orgs_shards(
    placed: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C2 registered the dedicated shard OLD before a restore at C1 replaced it by
    DEDICATED: C2 takes C1's record of that restore, which refuses a backup of DEDICATED
    taken before it ended, and holds OLD `replaced`, which no pass reaches. Another shard's
    restore stays at C1, and the org's own restores travel with its fenced rows."""
    sent: list[tuple[list[str], Any]] = []

    async def send(notices: list[str], *, conn: Any = None) -> None:
        sent.append((notices, conn))

    monkeypatch.setattr(pg_generations, "send", send)
    replaced = _whole_run(OLD, DEDICATED)
    c1 = _c1(restores=[replaced, _whole_run(9, 10), {**_whole_run(POOLED, 0), "org": ORG}])
    c1.shards.append({**_shard(OLD, "dedicated", ORG, "acme-1"), "state": "replaced"})
    c2 = _c2(namespaces=[_namespace("big", 12, DEDICATED, generation=5)])
    c2.shards.append(_shard(OLD, "dedicated", ORG, "acme-1"))
    cells = _Cells(c1, c2)
    assert await cell_move_content.take_over(cells, ORG) == 1
    statements = [(sql.split(" (")[0].split(" WHERE")[0], args) for sql, args in c2.executed]
    assert statements == [
        ("INSERT INTO loom.content_restores", tuple(replaced.values())),
        ("UPDATE loom.content_shards SET state = $2", (OLD, "replaced")),
    ]
    assert [s["state"] for s in c2.shards if s["shard"] == OLD] == ["replaced"]
    assert sent == [([":content_registry"], c2)]
    # A re-run copies the record again, which C2 keeps once, and sets nothing.
    assert await cell_move_content.take_over(cells, ORG) == 0
    assert [sql.split(" ")[0] for sql, _ in c2.executed[2:]] == ["INSERT"]
    assert len(sent) == 1


async def test_a_row_at_the_new_generation_naming_another_place_blocks(placed: Any) -> None:
    c2 = _c2(namespaces=[_namespace("docs", 11, POOLED, generation=5)])
    placed[POOLED] = {11: Placed(ORG_ID, 11, 5, "active", 1, ORG, "docs")}
    with pytest.raises(cell_move.Blocked, match="generation 5"):
        await cell_move_content.take_over(_Cells(_c1(), c2), ORG)


# -- removal --------------------------------------------------------------------------------


def _removal(placed: dict[int, dict[int, Placed]]) -> _Cells:
    c1 = _c1()
    c1.shards.append({**_shard(5), "state": content_directory.REPLACED})
    c1.shards.append({**_shard(OLD, "dedicated", ORG, "acme-1"), "state": "replaced"})
    c2 = _c2(
        namespaces=[_namespace("big", 12, DEDICATED, generation=6), _namespace("docs", 11, POOLED)]
    )
    # The pooled shard holds the namespace on it, and the row a namespace move left there.
    placed[POOLED] = {
        11: Placed(ORG_ID, 11, 4, "active", 2, ORG, "docs"),
        12: Placed(ORG_ID, 12, 3, "dropped", 1, "", ""),
    }
    return _Cells(c1, c2)


async def test_removal_leaves_ids_on_every_pooled_shard_detaches_and_forgets_backups(
    placed: Any, backups: _Backups, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every namespace of the org, on any shard, leaves its id on each pooled shard of C1
    that holds no row of it, so a rewound C1 issues it on none; C1's backups of the org's
    dedicated shards go, a replaced one's before the detach and the others once no look or
    backup of C1 can still write them."""
    cells = _removal(placed)
    order: list[str] = []
    sent: list[Any] = []

    async def guard() -> None:
        order.append(f"guard after {sorted(placed)}")

    async def send(notices: list[str], *, conn: Any = None) -> None:
        sent.append((notices, conn))
        order.append(f"detached, forgotten {[s for _, _, s in backups.forgotten]}")

    monkeypatch.setattr(pg_generations, "send", send)
    assert await cell_move_content.leave(cells, THE, guard) == 2
    assert placed[LOCAL] == {
        11: Placed(ORG_ID, 11, 4, "dropped", 2, "", ""),
        12: Placed(ORG_ID, 12, 6, "dropped", 2, "", ""),
    }
    assert placed[POOLED][11].state == "active" and placed[POOLED][12].generation == 3
    assert 5 not in placed and DEDICATED not in placed
    assert order == [f"guard after {sorted([POOLED, LOCAL])}", f"detached, forgotten {[OLD]}"]
    assert backups.forgotten == [(URL, 1, OLD), (URL, 1, DEDICATED)]
    c1 = cells.source_pg
    statements = [(sql.split(" WHERE")[0].split("(")[0], args) for sql, args in c1.executed]
    assert statements == [
        ("SELECT set_config", (THE.move_id, THE.owner)),
        ("DELETE FROM loom.content_shards", (ORG,)),
        ("DELETE FROM loom.content_warehouses AS w", (["acme-1"],)),
        ("DELETE FROM loom.content_restores", ([DEDICATED, OLD],)),
        ("DELETE FROM loom.leases", (f"content-writer:{ORG_ID}:",)),
    ]
    assert [s["shard"] for s in c1.shards if s["org"] == ORG] == []
    assert sent == [([":content_registry"], c1)]
    # A re-run writes nothing again and finds no shard to detach.
    assert await cell_move_content.leave(cells, THE, guard) == 0


@pytest.mark.parametrize("busy", ["lease", "backup"])
async def test_removal_waits_for_a_look_or_backup_of_the_source_on_a_detached_shard(
    placed: Any, backups: _Backups, monkeypatch: pytest.MonkeyPatch, busy: str
) -> None:
    cells = _removal(placed)
    if busy == "lease":
        cells.source_pg.live_backup_leases = 1
    else:
        backups.taking.add(DEDICATED)

    async def guard() -> None:
        return None

    async def send(notices: list[str], *, conn: Any = None) -> None:
        return None

    monkeypatch.setattr(pg_generations, "send", send)
    with pytest.raises(cell_move.Blocked, match=f"backing up content shard {DEDICATED}"):
        await cell_move_content.leave(cells, THE, guard)
    assert backups.forgotten == [(URL, 1, OLD)]
    # Once it has ended, a re-run forgets C1's backups of the shard it detached before.
    cells.source_pg.live_backup_leases = 0
    backups.taking.clear()
    await cell_move_content.leave(cells, THE, guard)
    assert backups.forgotten[1:] == [(URL, 1, DEDICATED)]


async def test_removal_passes_a_shard_the_source_replaced_and_c2_registered_before(
    placed: Any, backups: _Backups, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C2 registered OLD before a restore at C1 replaced it, and OLD's service is lost: the
    take-over set C2's row `replaced`, so removal's look for C1's backups of the shards it
    detached passes OLD's silent service, and a serving shard's failure still stops it."""
    cells = _removal(placed)
    cells.target_pg.shards.append(_shard(OLD, "dedicated", ORG, "acme-1"))
    reach = content_directory.writer_on

    async def writer_on(conn: Any, shard: Shard) -> Any:
        if shard.shard in lost:
            raise ConnectionError(f"shard {shard.shard} does not answer")
        return await reach(conn, shard)

    async def guard() -> None:
        return None

    async def send(notices: list[str], *, conn: Any = None) -> None:
        return None

    lost = {OLD}
    monkeypatch.setattr(content_directory, "writer_on", writer_on)
    monkeypatch.setattr(pg_generations, "send", send)
    await cell_move_content.take_over(cells, ORG)
    await cell_move_content.leave(cells, THE, guard)
    assert sorted({s for _, _, s in backups.forgotten}) == [DEDICATED, OLD]
    lost.add(DEDICATED)
    with pytest.raises(ConnectionError, match=f"shard {DEDICATED}"):
        await cell_move_content.leave(cells, THE, guard)


async def test_a_source_with_no_backup_destination_has_no_backups_to_forget(
    placed: Any, backups: _Backups, monkeypatch: pytest.MonkeyPatch
) -> None:
    cells = _removal(placed)
    cells.source = _source("")

    async def guard() -> None:
        return None

    async def send(notices: list[str], *, conn: Any = None) -> None:
        return None

    monkeypatch.setattr(pg_generations, "send", send)
    assert await cell_move_content.leave(cells, THE, guard) == 2
    assert backups.forgotten == []
