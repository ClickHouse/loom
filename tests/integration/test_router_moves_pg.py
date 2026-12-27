"""The directory's record of a move against a real Postgres (server/router/moves.py,
schemas/router_migrations/013_org_moves.sql).

After the flip: backups recorded only an hour past it, removal under a `remove` owner, the
end that frees the cells, a restore that stops the move until a `recover` settles its
record, a copy again's W, and the placement and arrival reads a restore settles rows by.

Needs LOOM_ROUTER_PG_DSN: a database of its own, never a cell's."""

from __future__ import annotations

import contextlib
import hashlib
import os
import secrets
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.router import directory, moves
from server.settings import settings


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    from tests.integration._pg_database import create_database, drop_database

    admin_dsn = os.environ.get("LOOM_ROUTER_PG_DSN") or pytest.skip("LOOM_ROUTER_PG_DSN not set")
    name, value = await create_database(admin_dsn)
    monkeypatch.setattr(settings, "router_pg_dsn", value)
    monkeypatch.setattr(directory, "_pool", None)
    async with contextlib.AsyncExitStack() as cleanup:
        cleanup.push_async_callback(drop_database, admin_dsn, name)
        cleanup.push_async_callback(directory.close)
        await directory.migrate()
        yield value


async def _cell(conn: Any, name: str, *, limit: int | None = None) -> None:
    await conn.execute(
        "INSERT INTO loom_router.cells (cell, host, state, mode, placements_max, "
        "credential_sha256, deployment_id) VALUES ($1, $2, 'serving', 'enforced', $3, $4, $5)",
        name,
        f"{name}.example.test",
        limit,
        hashlib.sha256(name.encode()).hexdigest(),
        f"dep-{name}",
    )


async def _org(conn: Any, org: str, cell: str) -> None:
    await conn.execute("INSERT INTO loom_router.placements (org, cell) VALUES ($1, $2)", org, cell)
    await conn.execute("UPDATE loom_router.cells SET placed = placed + 1 WHERE cell = $1", cell)
    await conn.execute(
        "INSERT INTO loom_router.org_directory (org, state, display_name, origin, version) "
        "VALUES ($1, 'active', $1, 'admin', 1)",
        org,
    )


def _owner(kind: str = "run") -> moves.Owner:
    return moves.Owner(secrets.token_hex(16), kind, f"loom-participant/{uuid.uuid4().hex}")


async def _placed(conn: Any, cell: str) -> int:
    return int(await conn.fetchval("SELECT placed FROM loom_router.cells WHERE cell = $1", cell))


@pytest.mark.asyncio
async def test_a_move_opens_counts_aborts_and_releases(dsn: str) -> None:
    import asyncpg

    a, b, c, full = (f"it-{uuid.uuid4().hex[:8]}" for _ in range(4))
    conn = await asyncpg.connect(dsn)
    try:
        for name in (a, b, c):
            await _cell(conn, name)
        await _cell(conn, full, limit=0)
        await _org(conn, "x", a)
        await _org(conn, "y", a)

        with pytest.raises(moves.MoveRefused, match="placed on"):
            await moves.open_move("x", b, c, _owner())
        with pytest.raises(moves.MoveRefused, match="quota") as full_refused:
            await moves.open_move("x", a, full, _owner())
        assert await conn.fetchval("SELECT count(*) FROM loom_router.moves") == 0
        # The check names what the open refuses, before any move opens.
        assert (await moves.check("x", a, full))["refusal"] == full_refused.value.reason
        assert (await moves.check("x", a, b))["refusal"] == ""

        first = _owner()
        move = await moves.open_move("x", a, b, first)
        assert (move.state, move.owner, move.from_cell, move.to_cell) == ("open", first.owner, a, b)
        assert await _placed(conn, b) == 1
        # One move per cell at a time, and one unfinished move per org.
        with pytest.raises(moves.MoveRefused, match="one move at a time") as busy:
            await moves.open_move("y", a, c, _owner())
        assert (await moves.check("y", a, c))["refusal"] == busy.value.reason
        found = await moves.check("x", a, b)
        assert (found["state"], found["cell"], found["move"]["move_id"]) == (
            "active",
            a,
            move.move_id,
        )
        assert found["cells"] == {
            a: {"state": "serving", "deployment_id": f"dep-{a}"},
            b: {"state": "serving", "deployment_id": f"dep-{b}"},
        }
        nowhere = await moves.check("nobody", a, "it-none")
        assert (nowhere["state"], nowhere["cell"], nowhere["move"]) == (None, None, None)
        assert list(nowhere["cells"]) == [a]

        # Only the current owner is replaced, and the replaced one is left to be waited for.
        second = _owner()
        with pytest.raises(moves.MoveRefused):
            await moves.take_over(move.move_id, second.owner, second)
        taken = await moves.take_over(move.move_id, first.owner, second)
        assert (taken.owner, list(taken.unwaited)) == (second.owner, [first.owner])
        assert set(taken.owners) == {first.owner, second.owner}
        waited = await moves.waited(move.move_id, second.owner, [first.owner])
        assert list(waited.unwaited) == []
        # A second report takes nothing off and writes no audit row.
        assert (await moves.waited(move.move_id, second.owner, [first.owner])) == waited

        # A run's owner cannot abort; an abort's owner takes over and aborts.
        with pytest.raises(moves.MoveRefused):
            await moves.abort(move.move_id, second.owner)
        stopper = _owner("abort")
        await moves.take_over(move.move_id, second.owner, stopper)
        with pytest.raises(moves.MoveRefused):
            await moves.take_over(move.move_id, stopper.owner, _owner())
        aborted = await moves.abort(move.move_id, stopper.owner)
        assert aborted.state == "aborted"
        assert await _placed(conn, b) == 0
        assert (await moves.abort(move.move_id, stopper.owner)).state == "aborted"
        assert await _placed(conn, b) == 0  # a second abort gives nothing back again

        # Both cells stay held until the abort's owner releases them.
        async with directory.session() as session:
            held = await moves.unfinished(session, "x")
        assert held is not None and (held.move_id, held.state) == (move.move_id, "aborted")
        await moves.release(move.move_id, stopper.owner)
        async with directory.session() as session:
            assert await moves.unfinished(session, "x") is None
        again = await moves.open_move("y", a, c, _owner())
        assert again.state == "open"
        assert [m.move_id for m in await moves.moves_of(None)] == [again.move_id, move.move_id]
        assert (await moves.check("x", a, b))["move"] is None
        actions = [
            r["action"]
            for r in await conn.fetch(
                "SELECT action FROM loom_router.audit WHERE action LIKE 'move%' ORDER BY id"
            )
        ]
        assert actions == [
            "move_open",
            "move_owner",
            "move_waited",
            "move_owner",
            "move_abort",
            "move_release",
            "move_open",
        ]
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_a_placement_changes_only_under_its_flipping_move_and_owner(dsn: str) -> None:
    import asyncpg

    a, b = (f"it-{uuid.uuid4().hex[:8]}" for _ in range(2))
    conn = await asyncpg.connect(dsn)
    try:
        await _cell(conn, a)
        await _cell(conn, b)
        await _org(conn, "x", a)
        owner = _owner()
        move = await moves.open_move("x", a, b, owner)
        flip = "UPDATE loom_router.placements SET cell = $2 WHERE org = $1"
        # An open move does not let the placement change.
        with pytest.raises(asyncpg.RaiseError, match="only at its move"):
            await conn.execute(flip, "x", b)
        await conn.execute(
            "UPDATE loom_router.moves SET state = 'flipping' WHERE move_id = $1", move.move_id
        )
        with pytest.raises(asyncpg.RaiseError, match="only at its move"):
            await conn.execute(flip, "x", b)  # the transaction names no owner
        async with conn.transaction():
            await conn.execute(
                "SELECT set_config('loom_router.move_owner', $1, true)", secrets.token_hex(16)
            )
            with pytest.raises(asyncpg.RaiseError, match="only at its move"):
                await conn.execute(flip, "x", b)
        async with conn.transaction():
            await conn.execute("SELECT set_config('loom_router.move_owner', $1, true)", owner.owner)
            await conn.execute(flip, "x", b)
        assert await conn.fetchval("SELECT cell FROM loom_router.placements WHERE org = 'x'") == b
        for sql in (
            "DELETE FROM loom_router.placements WHERE org = 'x'",
            "TRUNCATE loom_router.placements CASCADE",
        ):
            async with conn.transaction():
                await conn.execute(
                    "SELECT set_config('loom_router.move_owner', $1, true)", owner.owner
                )
                with pytest.raises(asyncpg.RaiseError):
                    await conn.execute(sql)
        await conn.execute(
            "INSERT INTO loom_router.placement_moves (move_id, org, from_cell, to_cell) "
            "VALUES ($1, 'x', $2, $3)",
            move.move_id,
            a,
            b,
        )
        with pytest.raises(asyncpg.RaiseError, match="appended once"):
            await conn.execute("DELETE FROM loom_router.placement_moves")
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_a_flip_needs_an_active_org_and_moves_the_placement_once(dsn: str) -> None:
    import asyncpg

    a, b = (f"it-{uuid.uuid4().hex[:8]}" for _ in range(2))
    conn = await asyncpg.connect(dsn)
    try:
        await _cell(conn, a)
        await _cell(conn, b)
        await _org(conn, "x", a)
        owner = _owner()
        move = await moves.open_move("x", a, b, owner)
        fed = await conn.fetchval("SELECT seq FROM loom_router.org_feed WHERE org = 'x'")

        # A suspension committed before the flip refuses it, and the move stays open.
        await conn.execute("UPDATE loom_router.org_directory SET state = 'suspended'")
        with pytest.raises(moves.MoveRefused, match="only an active org"):
            await moves.flipping(move.move_id, owner.owner)
        await conn.execute("UPDATE loom_router.org_directory SET state = 'active'")
        with pytest.raises(moves.MoveRefused):
            await moves.flipping(move.move_id, _owner().owner)  # not the move's owner
        with pytest.raises(moves.MoveRefused, match="only a flipping move"):
            await moves.flipped(move.move_id, owner.owner)

        answer = await moves.flipping(move.move_id, owner.owner)
        assert answer["move"]["state"] == "flipping"
        assert (answer["org_row"]["org"], answer["org_row"]["state"]) == ("x", "active")
        assert answer["peer_host"] == f"{b}.example.test"
        assert (await moves.flipping(move.move_id, owner.owner))["move"]["state"] == "flipping"

        done = await moves.flipped(move.move_id, owner.owner)
        assert done.state == "flipped"
        assert await conn.fetchval("SELECT cell FROM loom_router.placements WHERE org = 'x'") == b
        assert (await _placed(conn, a), await _placed(conn, b)) == (0, 1)
        recorded = await conn.fetch(
            "SELECT org, from_cell, to_cell FROM loom_router.placement_moves"
        )
        assert [tuple(r) for r in recorded] == [("x", a, b)]
        # The placement change is in the cells' feed.
        assert await conn.fetchval("SELECT seq FROM loom_router.org_feed WHERE org = 'x'") > fed
        # Once more is the same answer, and changes nothing.
        assert (await moves.flipped(move.move_id, owner.owner)).state == "flipped"
        assert (await _placed(conn, a), await _placed(conn, b)) == (0, 1)
        stopper = _owner("abort")
        await moves.take_over(move.move_id, owner.owner, stopper)
        with pytest.raises(moves.MoveRefused, match="only an open or flipping move"):
            await moves.abort(move.move_id, stopper.owner)
        actions = [
            r["action"]
            for r in await conn.fetch(
                "SELECT action FROM loom_router.audit WHERE action LIKE 'move_fl%' ORDER BY id"
            )
        ]
        assert actions == ["move_flipping", "move_flipped"]
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_a_flipping_move_aborts_and_keeps_its_placement(dsn: str) -> None:
    import asyncpg

    a, b = (f"it-{uuid.uuid4().hex[:8]}" for _ in range(2))
    conn = await asyncpg.connect(dsn)
    try:
        await _cell(conn, a)
        await _cell(conn, b)
        await _org(conn, "x", a)
        owner = _owner()
        move = await moves.open_move("x", a, b, owner)
        await moves.flipping(move.move_id, owner.owner)
        stopper = _owner("abort")
        await moves.take_over(move.move_id, owner.owner, stopper)
        assert (await moves.abort(move.move_id, stopper.owner)).state == "aborted"
        assert await conn.fetchval("SELECT cell FROM loom_router.placements WHERE org = 'x'") == a
        assert (await _placed(conn, a), await _placed(conn, b)) == (1, 0)
        with pytest.raises(moves.MoveRefused):
            await moves.flipped(move.move_id, owner.owner)
        # A restore of the target stops the aborted move; `recover` ends it and settles the
        # record, copying nothing again.
        restorer = _owner("restore")
        assert await moves.recovery(b, restorer) is not None
        found = {"cell": b, "row": None, "postgres_point": None, "clickhouse_point": None}
        await moves.restored(move.move_id, restorer.owner, found)
        recoverer = _owner("recover")
        await moves.take_over(move.move_id, restorer.owner, recoverer)
        # The recover's abort steps let the cells go before it settles the record: no move
        # of the org opens until then, so a recover rerun finds this one as its latest.
        await moves.release(move.move_id, recoverer.owner)
        with pytest.raises(moves.MoveRefused, match="recover --org x") as stopped:
            await moves.open_move("x", a, b, _owner())
        assert (await moves.check("x", a, b))["refusal"] == stopped.value.reason
        with pytest.raises(moves.MoveRefused, match="aborted with nothing copied again"):
            await moves.recovered(move.move_id, recoverer.owner, ["postgres"])
        settled = await moves.recovered(move.move_id, recoverer.owner, [])
        assert settled.settled == 1 and not settled.postgres_copied_at
        waited = await moves.waited(move.move_id, recoverer.owner, list(settled.unwaited))
        assert not waited.stopped()
        assert (await moves.open_move("x", a, b, _owner())).state == "open"
    finally:
        await conn.close()


async def _flipped(conn: Any, a: str, b: str, org: str) -> tuple[moves.Move, moves.Owner]:
    await _cell(conn, a)
    await _cell(conn, b)
    await _org(conn, org, a)
    owner = _owner()
    move = await moves.open_move(org, a, b, owner)
    await moves.flipping(move.move_id, owner.owner)
    return await moves.flipped(move.move_id, owner.owner), owner


async def _backdate(conn: Any, move_id: str, hours: int) -> Any:
    async with conn.transaction():
        await conn.execute("SET LOCAL session_replication_role = replica")
        await conn.execute(
            "UPDATE loom_router.placement_moves SET flipped_at = flipped_at - "
            "make_interval(hours => $2) WHERE move_id = $1",
            move_id,
            hours,
        )
    return await conn.fetchval(
        "SELECT flipped_at FROM loom_router.placement_moves WHERE move_id = $1", move_id
    )


@pytest.mark.asyncio
async def test_a_flipped_move_is_backed_up_removed_and_done(dsn: str) -> None:
    from datetime import timedelta

    import asyncpg

    a, b = (f"it-{uuid.uuid4().hex[:8]}" for _ in range(2))
    conn = await asyncpg.connect(dsn)
    try:
        move, run = await _flipped(conn, a, b, "x")
        flipped_at = await _backdate(conn, move.move_id, 2)
        early = moves.Backups(flipped_at + timedelta(minutes=30), "b1", flipped_at)
        with pytest.raises(moves.MoveRefused, match="an hour or more after the flip"):
            await moves.backed_up(move.move_id, early)
        remover = _owner("remove")
        taken = await moves.take_over(move.move_id, run.owner, remover)
        with pytest.raises(moves.MoveRefused, match="records no backup"):
            await moves.removing(move.move_id, remover.owner)
        late = flipped_at + timedelta(minutes=61)
        recorded = await moves.backed_up(move.move_id, moves.Backups(late, "b1", late))
        assert recorded.backups == moves.Backups(late, "b1", late).record()
        assert taken.flipped_at == flipped_at.isoformat()
        with pytest.raises(moves.MoveRefused, match="it ends once removal has run"):
            await moves.done(move.move_id, remover.owner)
        started = await moves.removing(move.move_id, remover.owner)
        assert started.removing_at
        assert (
            await moves.removing(move.move_id, remover.owner)
        ).removing_at == started.removing_at
        with pytest.raises(moves.MoveRefused, match="removal has started"):
            await moves.backed_up(move.move_id, moves.Backups(late, "b2", late))
        # Only a removal's owner ends the move.
        other = _owner("run")
        await moves.take_over(move.move_id, remover.owner, other)
        with pytest.raises(moves.MoveRefused, match="a removal's owner alone"):
            await moves.done(move.move_id, other.owner)
        remover = _owner("remove")
        await moves.take_over(move.move_id, other.owner, remover)
        ended = await moves.done(move.move_id, remover.owner)
        assert ended.state == "done"
        assert await conn.fetchval("SELECT count(*) FROM loom_router.move_cells") == 0
        assert (await moves.done(move.move_id, remover.owner)).state == "done"
        # A restore of the source may empty it of the org; one of the target holds it. Both
        # learn when the move opened, which a row's last change is judged against.
        opened = move.opened_at
        assert await moves.placed(a, ["x", "nobody"]) == {
            "x": {"cell": b, "host": f"{b}.example.test", "left": True, "last_opened": opened},
            "nobody": {"cell": None, "host": None, "left": False, "last_opened": None},
        }
        assert await moves.placed(b, ["x"]) == {
            "x": {"cell": b, "host": f"{b}.example.test", "left": False, "last_opened": opened}
        }
        # The arrival: a restore of the target before an hour past the flip may lack it.
        found = await moves.arrivals(b, flipped_at + timedelta(minutes=59))
        assert [(r["org"], r["move_id"]) for r in found] == [("x", move.move_id)]
        assert await moves.arrivals(b, flipped_at + timedelta(minutes=61)) == []
        assert await moves.arrivals(a, None) == []
        assert len(await moves.arrivals(b, None)) == 1
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_a_restore_stops_the_move_until_recover_takes_it(dsn: str) -> None:
    from datetime import UTC, datetime

    import asyncpg

    a, b = (f"it-{uuid.uuid4().hex[:8]}" for _ in range(2))
    conn = await asyncpg.connect(dsn)
    try:
        move, run = await _flipped(conn, a, b, "x")
        # The flip two hours back, so only the copy again's W refuses a backup started now.
        await _backdate(conn, move.move_id, 2)
        assert await moves.recovery(f"it-{uuid.uuid4().hex[:8]}", _owner("restore")) is None
        with pytest.raises(moves.MoveRefused, match="a restore's owner"):
            await moves.recovery(b, _owner("run"))
        restorer = _owner("restore")
        stopped = await moves.recovery(b, restorer)
        assert stopped is not None and stopped.owner == restorer.owner
        assert stopped.stopped() and stopped.unwaited == (run.owner,)
        row = {"state": "incoming", "move_id": move.move_id, "owner": run.owner}
        found = {"cell": b, "row": row, "postgres_point": None, "clickhouse_point": None}
        recorded = await moves.restored(move.move_id, restorer.owner, found)
        assert recorded.restores == ({**found, "owner": restorer.owner},)
        # Nothing but `recover` takes the move from the restore's owner.
        for kind in ("run", "abort", "remove"):
            with pytest.raises(moves.MoveRefused, match="recover"):
                await moves.take_over(move.move_id, restorer.owner, _owner(kind))
        with pytest.raises(moves.MoveRefused, match="a restore's owner"):
            await moves.take_over(move.move_id, restorer.owner, _owner("restore"))
        now = datetime.now(UTC)
        with pytest.raises(moves.MoveRefused, match="recover"):
            await moves.backed_up(move.move_id, moves.Backups(now, "b1", now))
        recoverer = _owner("recover")
        taken = await moves.take_over(move.move_id, restorer.owner, recoverer)
        assert taken.owner == recoverer.owner and taken.stopped()
        waited = await moves.waited(move.move_id, recoverer.owner, list(taken.unwaited))
        # The record waits for a recover's end, so a recover that stopped partway runs
        # again.
        assert waited.stopped() and waited.answer()["stopped"]
        again = _owner("recover")
        await moves.take_over(move.move_id, recoverer.owner, again)
        with pytest.raises(moves.MoveRefused, match="another run took it over"):
            await moves.recovered(move.move_id, recoverer.owner, [])
        settled = await moves.recovered(move.move_id, again.owner, ["clickhouse"])
        assert not settled.stopped() and settled.settled == 1
        assert settled.clickhouse_copied_at and not settled.postgres_copied_at
        with pytest.raises(moves.MoveRefused, match="no restore stopped"):
            await moves.take_over(move.move_id, again.owner, _owner("recover"))
        # The copy again moved ClickHouse's W: its backup starts an hour past it.
        copied = datetime.fromisoformat(settled.clickhouse_copied_at)
        with pytest.raises(moves.MoveRefused, match="the ClickHouse backup started"):
            await moves.backed_up(move.move_id, moves.Backups(copied, "b1", copied))
    finally:
        await conn.close()
