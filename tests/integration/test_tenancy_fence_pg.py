"""A move's store fence against a real Postgres (`loom.tenancy_fence`, migration 192,
server/core/cell_triggers.py), put on the tables a test writes as a move puts it: its
verdict by the org's tenancy state, table and operation, its refusal answered as 503
`ORG_MOVING`, the rows it marks dirty, and the waits a move relies on: a writer whose
trigger read `draining` before the fence write, under READ COMMITTED or REPEATABLE READ,
is outlasted by the transaction wait (`cell_attach_pg.wait_transactions`), and a dirty
mark racing a pass's claim loses no key. Each test runs in a database of its own
(`_pg_database`)."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.cli import cell_attach_pg
from server.core import cell_triggers, pg
from server.core.errors import OrgMovingError
from tests.integration._pg_database import own_database

_INSERT = "INSERT INTO loom.scope_generations (org, scope, generation) VALUES ($1, $2, 1)"
_BUMP = (
    "UPDATE loom.scope_generations SET generation = generation + 1 WHERE org = $1 AND scope = $2"
)
_DELETE = "DELETE FROM loom.scope_generations WHERE org = $1 AND scope = $2"
_JOB = (
    "INSERT INTO loom.knowledge_jobs (org, namespace, ingestion_id, source_uri, state, "
    "next_attempt_at, created_at, updated_at, user_id, version, row) "
    "VALUES ($1, 'ns', $2, 'uri', 'pending', now(), now(), now(), '-', 1, '{}'::jsonb)"
)
_STATE = (
    "UPDATE loom.tenancy SET state = $2, move_id = 'm1', owner = 'token-1', "
    "peer_cell = 'eu-2', peer_host = 'eu-2.example' WHERE org = $1"
)
_MARKS = (
    "SELECT pk ->> 'scope' AS scope, marks FROM loom.cell_move_dirty "
    "ORDER BY convert_to(pk ->> 'scope', 'UTF8')"
)
_CLAIM = (
    "WITH d AS (DELETE FROM loom.cell_move_dirty WHERE move_id = 'm1' RETURNING tbl, pk) "
    "INSERT INTO loom.cell_move_claimed (move_id, pass, tbl, pk) SELECT 'm1', 1, tbl, pk "
    "FROM d ON CONFLICT (move_id, tbl, pk) DO UPDATE SET pass = EXCLUDED.pass "
    "RETURNING pk ->> 'scope' AS scope"
)
_OWN = {"v": 1, "fields": {}}
# Loom's own sessions: marked as having run the tenancy check, read committed.
_LOOM = {"loom.tenancy_checked": "on", "default_transaction_isolation": "read committed"}


# The tables these tests write, which a move puts its fence on.
_FENCED = ("scope_generations", "knowledge_jobs")
_FENCES = (
    "SELECT c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid WHERE t.tgname = $1"
)


@contextlib.asynccontextmanager
async def _cell() -> AsyncIterator[tuple[str, Any]]:
    """A migrated database of an `enforced` cell holding `x` and `y`, its triggers created
    and the move's fence put on `_FENCED`, with an administrator's connection."""
    import asyncpg

    async with own_database() as dsn:
        conn = await asyncpg.connect(dsn, server_settings=_LOOM)
        await pg.init_connection(conn)
        try:
            await conn.execute("INSERT INTO loom.cell_first (is_first, cell) VALUES (true, 'eu-1')")
            await conn.execute("INSERT INTO loom.tenancy_mode (mode) VALUES ('enforced')")
            await conn.execute(
                "INSERT INTO loom.cell_self (current_fp, next_fp) VALUES ($1::jsonb, NULL)", _OWN
            )
            await conn.execute("INSERT INTO loom.tenancy (org) VALUES ('x'), ('y')")
            await cell_triggers.ensure(conn)
            # The boot puts no fence on any table: a move does, for its length.
            assert await conn.fetch(_FENCES, cell_triggers.FENCE_TRIGGER) == []
            for table in _FENCED:
                await conn.execute(
                    cell_triggers.create_statement(table, cell_triggers.FENCE_TRIGGER)
                )
            yield dsn, conn
        finally:
            await conn.close()


async def _session(dsn: str, **settings: str) -> Any:
    import asyncpg

    conn = await asyncpg.connect(dsn, server_settings={**_LOOM, **settings})
    await pg.init_connection(conn)
    return conn


async def _refused(conn: Any, sql: str, *args: Any) -> dict[str, Any]:
    """The DETAIL of the fence's refusal of `sql`, after checking the server's answer."""
    import asyncpg

    with pytest.raises(asyncpg.PostgresError) as refused:
        await conn.execute(sql, *args)
    e = refused.value
    assert e.sqlstate == pg.ORG_MOVING_SQLSTATE, e
    with pytest.raises(OrgMovingError) as answered:
        pg._raise_if_unavailable(e)
    assert (answered.value.status_code, answered.value.headers()) == (503, {"Retry-After": "5"})
    return json.loads(e.detail)


@pytest.mark.asyncio
async def test_the_fence_judges_each_write_by_the_orgs_state() -> None:
    async with _cell() as (dsn, admin):
        assert await cell_triggers.missing(admin) == []
        writer = await _session(dsn)
        try:
            # held: everything passes, nothing is marked.
            await writer.execute(_INSERT, "x", "s1")
            await writer.execute(_INSERT, "x", "*")
            assert await admin.fetch(_MARKS) == []

            # draining: everything but a new knowledge job, each row passed marked.
            await admin.execute(_STATE, "x", "draining")
            await writer.execute(_INSERT, "x", "s2")
            await writer.execute(_BUMP, "x", "s2")
            detail = await _refused(writer, _JOB, "x", "j1")
            assert detail == {
                "org": "x",
                "state": "draining",
                "peer_cell": "eu-2",
                "peer_host": "eu-2.example",
            }
            await writer.execute(_JOB, "y", "j1")  # another org is not fenced
            assert [tuple(r) for r in await admin.fetch(_MARKS)] == [("s2", 2)]

            # moving: only the narrowing writes, here a bump of the org-wide generation.
            await admin.execute(_STATE, "x", "moving")
            await writer.execute(_BUMP, "x", "*")
            assert (await _refused(writer, _INSERT, "x", "s3"))["state"] == "moving"
            await _refused(writer, _BUMP, "x", "s1")
            await _refused(writer, _DELETE, "x", "s1")
            await writer.execute(_INSERT, "y", "s3")
            assert [tuple(r) for r in await admin.fetch(_MARKS)] == [("*", 1), ("s2", 2)]

            # sealed, moved, incoming: only the move's own session.
            for state in ("sealed", "moved", "incoming"):
                await admin.execute(_STATE, "x", state)
                assert (await _refused(writer, _BUMP, "x", "*"))["state"] == state
                await writer.execute(_INSERT, "y", f"y-{state}")
            own = await _session(dsn, **{"loom.move_id": "m1", "loom.move_owner": "token-1"})
            stale = await _session(dsn, **{"loom.move_id": "m1", "loom.move_owner": "token-0"})
            try:
                await own.execute(_INSERT, "x", "copied")
                # A session of a move no row of this cell names under its owner.
                assert (await _refused(stale, _INSERT, "y", "s4"))["state"] == "superseded"
            finally:
                await own.close()
                await stale.close()

            # held again: everything passes.
            await admin.execute(_STATE, "x", "held")
            await writer.execute(_DELETE, "x", "s1")
        finally:
            await writer.close()


async def _horizon(conn: Any) -> int:
    return int(await conn.fetchval("SELECT pg_snapshot_xmax(pg_current_snapshot())::text"))


async def _outlasts(dsn: str, write: Any) -> None:
    """The fence write `moving`, then the transaction wait from a watcher: it must not
    return before `write` (the writer's commit) has run."""
    watcher = await _session(dsn)
    try:
        await watcher.execute(_STATE, "x", "moving")
        horizon = await _horizon(watcher)
        waiting = asyncio.ensure_future(
            cell_attach_pg.wait_transactions(watcher, horizon, cell_attach_pg.Wait(30))
        )
        await asyncio.sleep(1.0)
        assert not waiting.done(), "the wait returned while the writer was open"
        await write()
        await asyncio.wait_for(waiting, 30)
    finally:
        await watcher.close()


@pytest.mark.asyncio
async def test_a_read_committed_writer_that_read_draining_is_waited_out() -> None:
    async with _cell() as (dsn, admin):
        await admin.execute(_STATE, "x", "draining")
        writer = await _session(dsn)
        try:
            tx = writer.transaction()
            await tx.start()
            await writer.execute(_INSERT, "x", "rc")  # judged at `draining`: passed, marked
            await _outlasts(dsn, tx.commit)
        finally:
            await writer.close()
        assert [tuple(r) for r in await admin.fetch(_MARKS)] == [("rc", 1)]


@pytest.mark.asyncio
async def test_a_repeatable_read_writer_whose_snapshot_predates_the_fence_is_waited_out() -> None:
    async with _cell() as (dsn, admin):
        await admin.execute(_STATE, "x", "draining")
        writer = await _session(dsn)
        try:
            tx = writer.transaction(isolation="repeatable_read")
            await tx.start()
            await writer.fetchval("SELECT 1")  # its snapshot, before the fence write

            async def write_then_commit() -> None:
                # Its snapshot still shows `draining`: the fence passes and marks the row.
                await writer.execute(_INSERT, "x", "rr")
                await tx.commit()

            await _outlasts(dsn, write_then_commit)
        finally:
            await writer.close()
        assert [tuple(r) for r in await admin.fetch(_MARKS)] == [("rr", 1)]


@pytest.mark.asyncio
async def test_a_mark_racing_a_claim_loses_no_key() -> None:
    """A writer bumps a marked row and marks a new one while a pass claims: the claim waits
    for the bumped mark's lock and takes it once the write commits, and the new mark, which
    the claim's snapshot does not see, stays for the next pass."""
    async with _cell() as (dsn, admin):
        await admin.execute(_STATE, "x", "draining")
        writer = await _session(dsn)
        claimer = await _session(dsn)
        try:
            await writer.execute(_INSERT, "x", "k1")
            tx = writer.transaction()
            await tx.start()
            await writer.execute(_BUMP, "x", "k1")
            await writer.execute(_INSERT, "x", "k2")
            claim = asyncio.ensure_future(claimer.fetch(_CLAIM))
            await asyncio.sleep(1.0)
            assert not claim.done(), "the claim took a mark a running write holds"
            await tx.commit()
            claimed = await asyncio.wait_for(claim, 30)
        finally:
            await writer.close()
            await claimer.close()
        assert [r["scope"] for r in claimed] == ["k1"]
        assert [tuple(r) for r in await admin.fetch(_MARKS)] == [("k2", 1)]


_EXPIRED_KEY = (
    "INSERT INTO loom.idempotency (org, key_hash, subject, operation, request_digest, state, "
    "expires_at) VALUES ($1, $2, 's', 'memory.set', 'd', 'done', now() - interval '1 hour')"
)


@pytest.mark.asyncio
async def test_a_sweep_deletes_the_other_orgs_rows_and_leaves_a_fenced_orgs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cell-wide sweep deletes many orgs' rows in one statement, which the fence would
    refuse whole on one row of an org it fences: the sweep leaves that org's rows."""
    from server.core import idempotency

    async with _cell() as (dsn, admin):
        await admin.execute(
            cell_triggers.create_statement("idempotency", cell_triggers.FENCE_TRIGGER)
        )
        sweeper = await _session(dsn)
        monkeypatch.setattr(pg, "fetchrow", sweeper.fetchrow)
        monkeypatch.setattr(pg, "execute", sweeper.execute)
        try:
            await admin.execute(_EXPIRED_KEY, "x", "kx")
            for state in ("moving", "sealed", "moved", "incoming"):
                await admin.execute(_STATE, "x", state)
                await admin.execute(_EXPIRED_KEY, "y", f"ky-{state}")
                assert (await idempotency.sweep_expired(10))[0] == 1, state
                left = await admin.fetch("SELECT org FROM loom.idempotency ORDER BY org")
                assert [r["org"] for r in left] == ["x"], state
            # Held again, its expired key goes with the next sweep.
            await admin.execute(_STATE, "x", "held")
            assert (await idempotency.sweep_expired(10))[0] == 1
        finally:
            await sweeper.close()


# A head of org $1 that expired $4 ago.
_EXPIRED_HEAD = (
    "INSERT INTO loom.context_offloads (org, namespace, blob_key, agent, sha256, "
    "content_bytes, created_at, expires_at, write_id, location) VALUES ($1, 'ns', $2, 'a', "
    "'s', 1, now() - interval '2 hours', now() - $4::interval, gen_random_uuid(), $3)"
)


@pytest.mark.asyncio
async def test_an_offload_sweep_leaves_out_an_org_fenced_between_its_read_and_its_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The offloads sweep reads expired heads, deletes their objects, then the heads: an org
    a move fenced while the objects went keeps its heads, and the other orgs' go."""
    from datetime import timedelta

    from server.core import object_store
    from server.memory.store import pg_context_offloads

    async with _cell() as (dsn, admin):
        await admin.execute(
            cell_triggers.create_statement("context_offloads", cell_triggers.FENCE_TRIGGER)
        )
        sweeper = await _session(dsn)
        monkeypatch.setattr(pg, "fetch", sweeper.fetch)
        monkeypatch.setattr(pg, "fetchval", sweeper.fetchval)
        deleted: list[list[str]] = []
        fenced_as = "held"

        async def delete_locations(locations: list[str]) -> None:
            deleted.append(sorted(locations))
            await admin.execute(_STATE, "x", fenced_as)

        monkeypatch.setattr(object_store, "delete_locations", delete_locations)
        try:
            # x's head expired last, so each sweep reads it after y's.
            await admin.execute(_EXPIRED_HEAD, "x", "kx", "ch:#offload/x", timedelta(minutes=1))
            x_expiry = await admin.fetchval("SELECT expires_at FROM loom.context_offloads")
            for state in ("moving", "sealed", "moved", "incoming"):
                await admin.execute(_STATE, "x", "held")
                await admin.execute(
                    _EXPIRED_HEAD, "y", f"ky-{state}", f"ch:#offload/{state}", timedelta(hours=1)
                )
                fenced_as = state
                gone, last = await pg_context_offloads.sweep_expired(10)
                # The cursor is the latest expiry read: x's head, which the delete kept.
                assert gone == 1 and last == x_expiry, state
                assert deleted.pop() == [f"ch:#offload/{state}", "ch:#offload/x"], state
                left = await admin.fetch("SELECT org, blob_key FROM loom.context_offloads")
                assert [tuple(r) for r in left] == [("x", "kx")], state
            # Held again, its expired head goes with the next sweep.
            await admin.execute(_STATE, "x", "held")
            fenced_as = "held"
            assert (await pg_context_offloads.sweep_expired(10))[0] == 1
            assert await admin.fetch("SELECT org FROM loom.context_offloads") == []
        finally:
            await sweeper.close()


_QUIET_JOB = (
    "INSERT INTO loom.jobs (org, id, kind, state, lease_until, created_at) VALUES ($1, "
    "gen_random_uuid(), 'code_scip', 'done', now() - interval '40 days', "
    "now() - interval '40 days')"
)


@pytest.mark.asyncio
async def test_an_upload_jobs_delete_leaves_out_an_org_fenced_since_its_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The upload jobs' sweep reads its candidates, then deletes those still quiet: an org a
    move fenced between the two keeps its job, and the other orgs' go."""
    from server.core import election_fence, jobs

    async with _cell() as (dsn, admin):
        await admin.execute(cell_triggers.create_statement("jobs", cell_triggers.FENCE_TRIGGER))
        sweeper = await _session(dsn)
        monkeypatch.setattr(pg, "fetch", sweeper.fetch)
        try:
            await admin.execute(_QUIET_JOB, "x")
            await admin.execute(_QUIET_JOB, "y")
            with election_fence.bound(election_fence.UNFENCED):
                found = await jobs.enqueued_candidates("code_scip", 86400, after=None, limit=10)
                assert sorted(c.org for c in found) == ["x", "y"]
                await admin.execute(_STATE, "x", "moving")
                deleted = await jobs.delete_quiet("code_scip", 86400, found)
                assert [d.org for d in deleted] == ["y"]
                left = await admin.fetch("SELECT org FROM loom.jobs")
                assert [r["org"] for r in left] == ["x"]
                # Held again, the same candidates' delete takes its job.
                await admin.execute(_STATE, "x", "held")
                deleted = await jobs.delete_quiet("code_scip", 86400, found)
                assert [d.org for d in deleted] == ["x"]
            assert await admin.fetch("SELECT org FROM loom.jobs") == []
        finally:
            await sweeper.close()


_OUTBOX_ROW = (
    "INSERT INTO loom.governance_outbox (org, record_id, committed_at, kind, effect, filed_on, "
    "change_id, body) VALUES ($1, gen_random_uuid(), $2, 'memory.delete', 'restrictive', "
    "'namespace', 'c', '{}')"
)


@pytest.mark.asyncio
async def test_an_outbox_day_delete_leaves_out_the_orgs_its_check_left_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The governance drainer's Postgres day: the oldest-day read passes a day only a fenced
    org holds, the day's ids and its delete leave out the orgs fenced when its check began,
    held again or not, and the delete also leaves out an org fenced since."""
    from datetime import UTC, date, datetime, timedelta

    from server.core.store import governance_outbox as outbox

    day = date(2026, 1, 1)
    noon = datetime(2026, 1, 1, 12, tzinfo=UTC)

    async def orgs_left() -> list[tuple[str, date]]:
        rows = await admin.fetch("SELECT org, committed_at FROM loom.governance_outbox")
        return sorted((r["org"], r["committed_at"].astimezone(UTC).date()) for r in rows)

    async with _cell() as (dsn, admin):
        await admin.execute(
            cell_triggers.create_statement("governance_outbox", cell_triggers.FENCE_TRIGGER)
        )
        drainer = await _session(dsn)
        for name in ("fetch", "fetchval", "execute"):
            monkeypatch.setattr(pg, name, getattr(drainer, name))
        try:
            await admin.execute(_OUTBOX_ROW, "x", noon - timedelta(days=1))
            await admin.execute(_OUTBOX_ROW, "x", noon)
            await admin.execute(_OUTBOX_ROW, "y", noon)
            await admin.execute(_STATE, "x", "moving")
            assert await outbox.fenced_orgs() == ["x"]
            assert await outbox.oldest_day(in_pg=True) == day
            ids = await outbox.day_ids(day, outbox.FIRST_ID, 10, in_pg=True, fenced=["x"])
            assert len(ids) == 1
            # Held again before the delete: `x`'s row of the day was not checked, and stays.
            await admin.execute(_STATE, "x", "held")
            await outbox.delete_journalled(day, ["x"])
            assert await orgs_left() == [("x", date(2025, 12, 31)), ("x", day)]
            # Fenced after a check that read it: its fence would refuse the delete.
            await admin.execute(_STATE, "x", "moving")
            await outbox.delete_journalled(day, [])
            assert await orgs_left() == [("x", date(2025, 12, 31)), ("x", day)]
            await admin.execute(_STATE, "x", "held")
            await outbox.delete_journalled(day, [])
            assert await orgs_left() == [("x", date(2025, 12, 31))]
        finally:
            await drainer.close()


# A move's end at a cell it left: the row stays `moved` with its move cleared.
_ENDED = "UPDATE loom.tenancy SET state = 'moved', move_id = NULL WHERE org = $1"


@pytest.mark.asyncio
async def test_an_outbox_day_delete_takes_a_moved_orgs_rows_once_its_move_has_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `moved` org's outbox rows are left out while its move names the cell, and taken as
    any org's once the move has ended there: the fence, on the outbox for another org's
    move, passes that delete and still refuses the org's other writes."""
    from datetime import UTC, date, datetime

    from server.core.store import governance_outbox as outbox

    day = date(2026, 1, 1)
    noon = datetime(2026, 1, 1, 12, tzinfo=UTC)
    async with _cell() as (dsn, admin):
        await admin.execute(
            cell_triggers.create_statement("governance_outbox", cell_triggers.FENCE_TRIGGER)
        )
        drainer = await _session(dsn)
        for name in ("fetch", "fetchval", "execute"):
            monkeypatch.setattr(pg, name, getattr(drainer, name))
        try:
            await admin.execute(_OUTBOX_ROW, "x", noon)
            await admin.execute(_OUTBOX_ROW, "y", noon)
            await admin.execute(_INSERT, "x", "s1")
            await admin.execute(_STATE, "x", "moved")
            assert await outbox.fenced_orgs() == ["x"]
            await _refused(drainer, "DELETE FROM loom.governance_outbox WHERE org = $1", "x")
            await outbox.delete_journalled(day, [])
            left = await admin.fetch("SELECT org FROM loom.governance_outbox")
            assert [r["org"] for r in left] == ["x"]

            await admin.execute(_ENDED, "x")
            assert await outbox.fenced_orgs() == []
            assert await outbox.oldest_day(in_pg=True) == day
            assert len(await outbox.day_ids(day, outbox.FIRST_ID, 10, in_pg=True)) == 1
            await outbox.delete_journalled(day, [])
            assert await admin.fetch("SELECT org FROM loom.governance_outbox") == []
            assert (await _refused(drainer, _OUTBOX_ROW, "x", noon))["state"] == "moved"
            await _refused(drainer, _INSERT, "x", "s2")
            # Only the outbox's delete opens when the move ends: other tables stay fenced.
            await _refused(drainer, _DELETE, "x", "s1")
        finally:
            await drainer.close()
