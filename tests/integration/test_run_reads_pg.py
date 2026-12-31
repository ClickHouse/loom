"""A run's record under the Postgres authority (`server.memory.store.run_reads_pg`): a
duplicate row adds nothing, another reader's read of the same namespace is a row of its
own that erasing the first reader leaves, a run keeps the first begin row stored, a run
begun again over its expired rows is recorded anew before the sweep reaches them, a
retention pass deletes the rows past their expiry and keeps a fresh one, the erasure
steps leave none of their scope's rows, a read recorded after an erasure was asked for is
not its residue, and an org's deletion pages through its rows on the whole key, the
readers' array included. Runs in a database of its own; needs only
LOOM_PG_DSN."""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import pg
from server.core.datetimes import naive_utc_now
from server.erasure.store import org_scope, steps_pg
from server.erasure.store.mutations import recorded_scope
from server.memory.app import run_reads
from server.memory.domain.labels import Claims, principal_of
from server.memory.store import run_reads_pg
from server.settings import settings
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio

BOT = principal_of(Claims("sa:x", token_id="jti-x", is_service_account=True))


@contextlib.asynccontextmanager
async def _authority(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    import asyncpg

    async with own_database() as dsn:
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        await pg.close_pool()
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(pg, "_expected", None)
        admin = await asyncpg.connect(dsn)
        try:
            yield admin
        finally:
            await admin.close()
            await pg.close_pool()


def _read(key: str, ns: str, *, session: str = "-", own: str = "team") -> dict[str, Any]:
    """A read row of `ns` by a request that named `own` as its namespace."""
    ident = run_reads.Ident(session_id=session, namespace=own, actor="sa:x")
    return run_reads._row("acme", key, "read", ns, 0, "", BOT, ident)


async def test_a_duplicate_row_adds_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _authority(monkeypatch) as admin:
        row = _read("run:a", "r1")
        await run_reads_pg.insert([row])
        await run_reads_pg.insert([row])
        assert await admin.fetchval("SELECT count(*) FROM loom.run_reads") == 1
        got = await run_reads.reads_of("acme", "run:a")
        assert got.entries == frozenset({"r1#0"})


async def test_each_reader_s_read_is_kept_for_its_own_erasure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bot reads `r1` under one run for two people: erasing one leaves the run's record
    of the other's read."""
    async with _authority(monkeypatch) as admin:
        rows = []
        for person in ("ana@example.com", "bo@example.com"):
            reader = principal_of(Claims(person, token_id=f"jti-{person}", act="sa:x"))
            assert reader is not None
            ident = run_reads.Ident(user_id=person, namespace="team", actor=person)
            rows.append(run_reads._row("acme", "run:a", "read", "r1", 0, "", reader, ident))
        await run_reads_pg.insert(rows)
        await run_reads_pg.insert(rows)
        assert await admin.fetchval("SELECT count(*) FROM loom.run_reads") == 2
        await steps_pg.delete_pg_run_reads_by_user("acme", "ana@example.com", ["ana@example.com"])
        assert (await run_reads.reads_of("acme", "run:a")).entries == frozenset({"r1#0"})


async def test_a_run_keeps_the_first_begin_row_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _authority(monkeypatch) as admin:
        other = principal_of(Claims("sa:y", token_id="jti-y", is_service_account=True))
        assert other is not None
        await run_reads.begin("acme", "a", BOT)
        await run_reads.begin("acme", "a", other)
        await run_reads.begin("acme", "a", BOT)
        assert await admin.fetchval("SELECT count(*) FROM loom.run_reads") == 1
        found = await run_reads.family_of_run("acme", "a", fresh=True)
        assert found is not None and found.family == "sa:x"


async def test_a_run_begun_again_over_its_expired_rows_is_recorded_anew(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rows past their expiry that the sweep has not deleted yet read as gone, and never
    hold back the rows of a run begun again under the same id."""
    async with _authority(monkeypatch) as admin:
        other = principal_of(Claims("sa:y", token_id="jti-y", is_service_account=True))
        assert other is not None
        await run_reads.begin("acme", "a", other)
        await run_reads_pg.insert([_read("run:a", "r1")])
        await admin.execute("UPDATE loom.run_reads SET expires_at = now() - interval '1 day'")
        assert await run_reads.family_of_run("acme", "a", fresh=True) is None
        await run_reads.begin("acme", "a", BOT)
        await run_reads_pg.insert([_read("run:a", "r1")])
        found = await run_reads.family_of_run("acme", "a", fresh=True)
        assert found is not None and found.family == "sa:x"
        assert (await run_reads.reads_of("acme", "run:a")).entries == frozenset({"r1#0"})
        assert await admin.fetchval("SELECT count(*) FROM loom.run_reads") == 2


async def test_a_sweep_deletes_expired_rows_and_keeps_a_fresh_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _authority(monkeypatch) as admin:
        old = _read("run:old", "r1")
        old["expires_at"] = naive_utc_now() - timedelta(days=1)
        await run_reads_pg.insert([old, _read("run:new", "r1")])
        deleted, _ = await run_reads_pg.sweep_expired(100)
        assert deleted == 1
        assert await admin.fetchval("SELECT array_agg(run_key) FROM loom.run_reads") == ["run:new"]


async def test_a_read_recorded_after_an_erasure_was_asked_for_is_not_its_residue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reader who goes on reading in an erased scope records reads, and item reads,
    behind the step; one recorded in the erasure's own second is still its residue, and so
    is every item read of a namespace, which serves no document once erased."""
    asked = datetime(2030, 1, 1, 12, 0, 0, 500_000, tzinfo=UTC)
    scopes = [
        ("namespace", "r1"),
        ("session", json.dumps({"namespace": "team", "session_id": "s1"})),
        ("user_id", "sa:x"),
    ]
    tables = ("loom.run_reads", "loom.run_read_items")
    async with _authority(monkeypatch) as admin:
        row = _read("run:a", "r1", session="s1")
        item = {**row, "kind": "item", "item": "doc-1"}
        await run_reads_pg.record([row], [item])
        for recorded, left in ((asked + timedelta(seconds=1), 0), (asked, 1)):
            for table in tables:
                await admin.execute(f"UPDATE {table} SET first_read_at = $1", recorded)
            with recorded_scope(asked):
                for scope_type, value in scopes:
                    counts = await steps_pg.pg_residue("acme", scope_type, value)
                    items = 1 if scope_type == "namespace" else left
                    assert [counts[f"pg:{t}"] for t in tables] == [left, items], scope_type


async def test_the_erasure_steps_leave_none_of_their_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _authority(monkeypatch) as admin:
        await run_reads_pg.insert(
            [
                _read("run:a", "r1"),
                _read("run:b", "r2", session="s1"),
                _read("run:c", "r3"),
                # Another namespace's session of the same id.
                _read("run:d", "r4", session="s1", own="other"),
            ]
        )
        await steps_pg.delete_pg_run_reads_by_namespace("acme", "r1")
        await steps_pg.delete_pg_run_reads_by_session("acme", "team", "s1")
        left = "SELECT array_agg(namespace ORDER BY namespace) FROM loom.run_reads"
        assert await admin.fetchval(left) == ["r3", "r4"]
        await steps_pg.delete_pg_run_reads_by_user("acme", "sa:x", ["SA:X"])
        assert await admin.fetchval("SELECT count(*) FROM loom.run_reads") == 0


async def test_an_orgs_deletion_pages_on_the_readers_array(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rows that differ only in `subjects`, some of whose elements the array's text form
    quotes, go one a batch, in key order: each cursor reads back as the array it was taken
    from (a `"null"` element as the string: a cursor of `{NULL}` sorts after the next row,
    which the walk would then skip). Another org's row stays."""
    async with _authority(monkeypatch) as admin:
        row = _read("run:a", "r1")
        # In key order.
        readers: tuple[list[str], ...] = (
            [],
            ["ana lee", 'o"brien, {x}\\y'],
            ["null"],
            ["nz"],
        )
        await run_reads_pg.insert([{**row, "subjects": s} for s in readers])
        await run_reads_pg.insert([{**row, "org": "beta"}])
        (batch,) = [b for b in org_scope.PG_ORG_BATCHES if b.table == "loom.run_reads"]
        after: list[str] | None = None
        async with admin.transaction():
            for subjects in readers:
                n, _, after = await org_scope.delete_pg_batch(admin, "acme", batch, after, 1)
                assert n == 1 and after is not None
                assert await admin.fetchval("SELECT $1::text::text[]", after[-1]) == subjects
            n, _, after = await org_scope.delete_pg_batch(admin, "acme", batch, after, 1)
            assert (n, after) == (0, None)
        assert "pg:loom.run_reads" not in await org_scope.pg_counts("acme")
        assert await org_scope.pg_counts("beta") == {"pg:loom.run_reads": 1}
