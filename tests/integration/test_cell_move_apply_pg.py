"""The Postgres steps of `loom cell move apply` (server/cli/cell_move_apply.py) between two
migrated, enforced cells: the drain marks the org's writes at C1 and a pass copies their
units, the Postgres fence refuses them, and a lift gives them back; the seal waits for
each C1 reader below it until the reader's own window passes, and lifts on a reader of an
earlier build; the flip writes C2's registry row only under the run's owner, and C2's
switch waits until every C2 reader has read that row; an abort after the registry write
gives C1 the org back before it empties C2, deletes the row and drops the move's fence from
both cells, and refuses once C2's switch has committed.

Needs LOOM_PG_DSN."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import cell_move, cell_move_copy
from server.cli import cell_move_apply as apply
from server.cli import cell_move_inventory as inventory
from server.core import cell_triggers, org_registry, pg
from server.core.schema import pg_migrate
from tests.integration._pg_database import create_database, drop_database

MOVE = cell_move_copy.Move("a" * 32, "b" * 32, "x")
_FENCES = (
    "SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
    "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'loom' AND t.tgname = $1"
)
_LOOM = {"loom.tenancy_checked": "on", "default_transaction_isolation": "read committed"}
_PROBE = (
    'CREATE TABLE loom.move_probe (org text COLLATE "C" NOT NULL, namespace text '
    'COLLATE "C" NOT NULL, id int NOT NULL, body text, PRIMARY KEY (org, namespace, id))'
)


@contextlib.asynccontextmanager
async def _cell(admin_dsn: str, name: str, x_state: str) -> AsyncIterator[tuple[str, Any]]:
    """A migrated, enforced cell `name` with the probe table, holding `x` in `x_state`
    under the move and `y` as `held`; its DSN and the mover's connection to it."""
    import asyncpg

    db, dsn = await create_database(admin_dsn)
    try:

        @contextlib.asynccontextmanager
        async def _connect() -> AsyncIterator[Any]:
            conn = await asyncpg.connect(dsn)
            try:
                yield conn
            finally:
                await conn.close()

        await pg_migrate.migrate(connect=_connect)
        conn = await asyncpg.connect(dsn, server_settings={**_LOOM, **cell_move_copy.TEXT_SETTINGS})
        await pg.init_connection(conn)
        try:
            await conn.execute(_PROBE)
            await conn.execute(
                "INSERT INTO loom.cell_first (is_first, cell) VALUES (true, $1)", name
            )
            await conn.execute("INSERT INTO loom.tenancy_mode (mode) VALUES ('enforced')")
            await conn.execute(
                "INSERT INTO loom.cell_self (current_fp, next_fp) VALUES ($1::jsonb, NULL)",
                {"v": 1, "fields": {}},
            )
            peer = "eu-1" if x_state == "incoming" else None
            await conn.execute(
                "INSERT INTO loom.tenancy (org, state, move_id, owner, peer_cell, change_seq) "
                "VALUES ('x', $1, $2, $3, $4, nextval('loom.orgs_change_seq')), "
                "('y', 'held', NULL, NULL, NULL, nextval('loom.orgs_change_seq'))",
                x_state,
                MOVE.move_id,
                MOVE.owner,
                peer,
            )
            await cell_triggers.ensure(conn)
            # The boot puts no fence on: the move does, on the probe and every org table.
            assert await cell_triggers.put_fence(conn) == []
            yield dsn, conn
        finally:
            await conn.close()
    finally:
        await drop_database(admin_dsn, db)


@contextlib.asynccontextmanager
async def _cells(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[apply.Run, str]]:
    """C1 (eu-1) holding `x` under the move, C2 (eu-2) with `x` incoming, and a run over
    the probe table, which the inventory classes `fenced` for the test; C1's DSN."""
    import asyncpg

    admin = os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
    monkeypatch.setattr(
        inventory, "POSTGRES", {**inventory.POSTGRES, "move_probe": inventory.Table("fenced")}
    )

    async def _no_constraints(*args: Any) -> None:
        return None

    monkeypatch.setattr(apply.fence, "drop", _no_constraints)
    async with (
        _cell(admin, "eu-1", "held") as (c1_dsn, c1),
        _cell(admin, "eu-2", "incoming") as (_, c2),
    ):
        probe = await cell_move_copy.pg_table(c1, c2, "move_probe")
        limits = apply.Limits(max_window=60.0, drain_timeout=30.0, wait=10.0)
        source = SimpleNamespace(
            cell="eu-1", ch_cluster="", ch_database="c1", ch_telemetry_database="c1_telemetry"
        )
        cells = cell_move.Cells(source, c1, c2, None, None)  # type: ignore[arg-type]
        same_major = await cell_move_copy.pg_major(c1) == await cell_move_copy.pg_major(c2)
        run = apply.Run(
            cells=cells,
            directory=None,  # type: ignore[arg-type]
            ident=MOVE,
            limits=limits,
            pg_tables=[probe],
            pg_window=[],
            ch_tables=[],
            ch_window=[],
            fmt="binary" if same_major else "text",
            c1=apply.fence.Side(None),
            fenced=[],
            sets=cell_move_copy.PartSets(
                apply.fence.Side(None), apply.fence.Side(None), cells.databases(), 1
            ),
            pause=apply.Pause(limits.max_window),
        )
        writer = await asyncpg.connect(c1_dsn, server_settings=_LOOM)
        try:
            run.cells.writer = writer  # type: ignore[attr-defined]
            yield run, c1_dsn
        finally:
            await writer.close()


async def _rows(conn: Any, org: str = "x") -> list[tuple[Any, ...]]:
    rows = await conn.fetch(
        "SELECT * FROM loom.move_probe WHERE org = $1 ORDER BY namespace, id", org
    )
    return [tuple(r) for r in rows]


async def _state(conn: Any) -> str:
    return str(await conn.fetchval("SELECT state FROM loom.tenancy WHERE org = 'x'"))


async def _write(run: apply.Run, org: str, namespace: str, id_: int) -> None:
    """A write of the org's row by a session of C1 that is not the move's."""
    await run.cells.writer.execute(  # type: ignore[attr-defined]
        "INSERT INTO loom.move_probe VALUES ($1, $2, $3, 'v') "
        "ON CONFLICT (org, namespace, id) DO UPDATE SET body = 'w'",
        org,
        namespace,
        id_,
    )


@pytest.mark.asyncio
async def test_the_drain_marks_writes_the_fence_refuses_them_and_a_lift_gives_them_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncpg

    async with _cells(monkeypatch) as (run, _):
        c1, c2 = run.cells.source_pg, run.cells.target_pg
        for namespace in ("a", "b"):
            await _write(run, "x", namespace, 1)
        await apply.copy_pg(run, run.pg_tables[0])
        assert await _rows(c2) == await _rows(c1)

        assert await apply.write_state(c1, "x", MOVE.move_id, MOVE.owner, ("held",), "draining")
        await apply.wait_out(run, "the drain's fence")
        await _write(run, "x", "c", 2)
        await _write(run, "x", "a", 1)
        await _write(run, "y", "a", 1)
        dirty = await c1.fetch(
            "SELECT tbl, pk FROM loom.cell_move_dirty WHERE move_id = $1", MOVE.move_id
        )
        keys = [
            (r["tbl"], json.loads(r["pk"]) if isinstance(r["pk"], str) else r["pk"]) for r in dirty
        ]
        assert sorted((tbl, pk["namespace"]) for tbl, pk in keys) == [
            ("move_probe", "a"),
            ("move_probe", "c"),
        ]
        assert await apply.dirty_pass(run, inventory.PRECOPIED) == 2
        assert await _rows(c2) == await _rows(c1)
        for table in ("cell_move_dirty", "cell_move_claimed"):
            assert await c1.fetchval(f"SELECT count(*) FROM loom.{table}") == 0

        await apply.fence_postgres(run)
        assert await _state(c1) == "moving" and run.pause.started is not None
        with pytest.raises(asyncpg.PostgresError) as refused:
            await _write(run, "x", "d", 3)
        assert refused.value.sqlstate == pg.ORG_MOVING_SQLSTATE
        await _write(run, "y", "b", 2)  # another org's writes pass

        await apply.lift(run)
        assert await _state(c1) == "held"
        await _write(run, "x", "d", 3)
        assert await c1.fetchval("SELECT count(*) FROM loom.cell_move_dirty") == 0


@pytest.mark.asyncio
async def test_the_seal_waits_for_a_reader_below_it_until_its_window_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _cells(monkeypatch) as (run, _):
        c1 = run.cells.source_pg
        for frm, to in (("held", "draining"), ("draining", "moving")):
            assert await apply.write_state(c1, "x", MOVE.move_id, MOVE.owner, (frm,), to)
        # One reader keeps up; one stopped at seq 0 (its row is older than its quiet bound),
        # a second into its window of three, which ends within the pause: it is waited for.
        await c1.execute(
            "INSERT INTO loom.cell_readers "
            "(participant, read_at, orgs_seq, window_s, quiet_s) "
            "VALUES ('keeps-up', now(), 1000000, 30, 10), "
            "('stopped', now() - interval '1 second', 0, 3, 0.5)"
        )
        started = time.monotonic()
        seq = await apply.seal(run)
        assert time.monotonic() - started >= 1.5
        assert await _state(c1) == "sealed"
        assert await org_registry.unacknowledged(c1, seq) == []

        # A reader of a build that writes no window lifts the run.
        await apply.lift(run)
        for frm, to in (("held", "draining"), ("draining", "moving")):
            assert await apply.write_state(c1, "x", MOVE.move_id, MOVE.owner, (frm,), to)
        await c1.execute(
            "INSERT INTO loom.cell_readers (participant, read_at, orgs_seq) "
            "VALUES ('earlier-build', now(), 0)"
        )
        with pytest.raises(cell_move.Lifted, match="earlier-build"):
            await apply.seal(run)


@pytest.mark.asyncio
async def test_the_flip_writes_c2s_registry_row_and_switches_once_c2s_readers_read_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[list[str]] = []

    async def _notify(notices: list[str], **kwargs: Any) -> None:
        sent.append(notices)

    monkeypatch.setattr(apply.pg_generations, "notify", _notify)
    async with _cells(monkeypatch) as (run, _):
        c2 = run.cells.target_pg
        org_row = {
            "org": "x",
            "state": "active",
            "display_name": "X",
            "legacy_name": False,
            "origin": "admin",
            "version": 3,
            "created_at": "2030-01-01T00:00:00+00:00",
            "updated_at": "2030-01-01T00:00:00+00:00",
            "owner_claim_sha256": None,
            "owner_claim_expires_at": None,
            "owner_claim_version": 0,
            "claimed_at": None,
        }
        # A run whose owner C2's row does not name writes nothing.
        other = apply.Run(
            **{**run.__dict__, "ident": cell_move_copy.Move(MOVE.move_id, "c" * 32, "x")}
        )
        with pytest.raises(cell_move.Blocked):
            await apply.write_registry(other.cells, other.ident, org_row)
        assert await c2.fetchval("SELECT count(*) FROM loom.orgs WHERE org = 'x'") == 0

        await apply.write_registry(run.cells, run.ident, org_row)
        row = await c2.fetchrow("SELECT state, version, change_seq FROM loom.orgs WHERE org = 'x'")
        assert (row["state"], row["version"]) == ("active", 3)
        await c2.execute(
            "INSERT INTO loom.cell_readers (participant, read_at, orgs_seq, window_s) "
            "VALUES ('c2-reader', now(), $1, 30)",
            row["change_seq"] - 1,
        )
        switch = asyncio.create_task(apply.switch(run.cells, run.ident))
        await asyncio.sleep(1.5)
        assert not switch.done() and await _state(c2) == "incoming"
        await c2.execute("UPDATE loom.cell_readers SET orgs_seq = $1", row["change_seq"])
        assert await asyncio.wait_for(switch, 10) is True
        held = await c2.fetchrow(
            "SELECT state, move_id, peer_cell, source_residue FROM loom.tenancy WHERE org = 'x'"
        )
        assert tuple(held) == ("held", MOVE.move_id, "eu-1", True)
        kinds = await c2.fetch(
            "SELECT kind FROM loom.cache_generations WHERE org = 'x' ORDER BY kind"
        )
        assert [r["kind"] for r in kinds] == sorted(apply.FLIP_GENERATIONS)
        assert len(sent) == 1 and len(sent[0]) == len(apply.FLIP_GENERATIONS)
        # A re-run finds the switch done, and writes the registry row no more.
        assert await apply.switch(run.cells, run.ident) is False
        await apply.write_registry(other.cells, other.ident, org_row)


class _Directory:
    """The router's answers an abort reads, for a move that is `flipping`."""

    def __init__(self) -> None:
        self.move = {
            "move_id": MOVE.move_id,
            "org": "x",
            "state": "flipping",
            "owner": MOVE.owner,
            "from_cell": "eu-1",
            "to_cell": "eu-2",
            "owners": {MOVE.owner: {"kind": "run"}},
            "unwaited": [],
        }
        self.calls: list[str] = []

    async def check(self, org: str, from_cell: str, to_cell: str) -> dict[str, Any]:
        return {"move": self.move}

    async def call(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        self.calls.append(path.rsplit("/", 1)[-1])
        if path.endswith("/owner"):
            self.move = {**self.move, "owner": body["owner"]["owner"]}
        elif path.endswith("/abort"):
            self.move = {**self.move, "state": "aborted"}
        elif path.endswith("/release"):
            self.move = {**self.move, "state": "aborted"}
        return self.move


@pytest.mark.asyncio
async def test_an_abort_after_the_registry_write_deletes_it_and_refuses_after_the_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _nothing(*args: Any, **kwargs: Any) -> Any:
        return None

    monkeypatch.setattr(cell_move, "check_stores", _nothing)
    monkeypatch.setattr(apply.fence, "side", _nothing)
    monkeypatch.setattr(cell_move.settings, "cell", "eu-2")
    async with _cells(monkeypatch) as (run, _):
        c1, c2 = run.cells.source_pg, run.cells.target_pg
        # C1 serves the org again while C2 is emptied, its row still naming the move.
        while_emptied: list[tuple[Any, ...]] = []

        async def _empty(cells: Any, move: Any) -> None:
            row = await c1.fetchrow("SELECT state, move_id FROM loom.tenancy WHERE org = 'x'")
            while_emptied.append(tuple(row))

        monkeypatch.setattr(cell_move, "_empty_target", _empty)
        await c2.execute(
            "INSERT INTO loom.orgs (org, state, change_seq) "
            "VALUES ('x', 'active', nextval('loom.orgs_change_seq'))"
        )
        assert await apply.write_state(c1, "x", MOVE.move_id, MOVE.owner, ("held",), "draining")

        # Once C2's switch has committed, the abort refuses and changes nothing at C1.
        await c2.execute("UPDATE loom.tenancy SET state = 'held' WHERE org = 'x'")
        with pytest.raises(cell_move.Refused, match="apply"):
            await cell_move.abort(run.cells, _Directory(), "x")  # type: ignore[arg-type]
        assert await _state(c1) == "draining"

        await c2.execute("UPDATE loom.tenancy SET state = 'incoming' WHERE org = 'x'")
        directory = _Directory()
        done = await cell_move.abort(run.cells, directory, "x")  # type: ignore[arg-type]
        assert done["state"] == "aborted"
        assert directory.calls == ["owner", "abort", "release"]
        assert await c2.fetchval("SELECT count(*) FROM loom.orgs WHERE org = 'x'") == 0
        assert await _state(c2) == "moved"
        assert while_emptied == [("held", MOVE.move_id)]
        row = await c1.fetchrow("SELECT state, move_id, owner FROM loom.tenancy WHERE org = 'x'")
        assert tuple(row) == ("held", None, None)
        # The move's fence is off both cells' tables.
        for conn in (c1, c2):
            assert not await conn.fetchval(_FENCES, cell_triggers.FENCE_TRIGGER)
