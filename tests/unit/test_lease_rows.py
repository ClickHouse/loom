"""Lease rows in Postgres mode (`server.core.leases.RowLease`) against an in-memory stand-in
for `loom.leases` that answers the module's statements as the table would
(tests/integration/test_lease_rows_pg.py runs them on Postgres): a second taker gets a name
only after its expiry, and with a larger token; a renewal after a takeover finds the lease
lost; a release by a stale holder deletes nothing; a take whose answer was lost deletes its
row; the holder reads see the row; the sweep deletes rows an hour past their expiry.
ClickHouse-only uses the KeeperMap key whatever the caller asks for."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from server.core import leases, pg
from server.core.pg import PostgresUnavailableError
from tests.unit.claims_fake import FakeLockTable


class _Rows:
    """loom.leases in memory: name -> [holder, token, renewed_at, ttl_s, nonce], times on
    this process's monotonic clock (the database clock here), and the sequence."""

    def __init__(self) -> None:
        self.rows: dict[str, list[Any]] = {}
        self.seq = 0
        self.sent: list[str] = []
        # The next take lands, and its answer is lost.
        self.lose_answer = False

    def live(self, name: str, now: float) -> bool:
        row = self.rows.get(name)
        return row is not None and row[2] + row[3] >= now

    def age(self, name: str, seconds: float) -> None:
        """Move the row's last renewal `seconds` into the past."""
        self.rows[name][2] -= seconds

    def take_over(self, name: str, holder: str) -> None:
        """Another take replaces the row, as after its expiry."""
        self.seq += 1
        self.rows[name] = [holder, self.seq, time.monotonic(), self.rows[name][3], uuid.uuid4()]

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        now = time.monotonic()
        if sql == leases.ROW_TAKE:
            self.sent.append("take")
            name, holder, nonce, ttl_s = args
            before = self.rows.get(name)
            if self.live(name, now):
                return [{"token": None, "holder": before[0]}]
            self.seq += 1
            self.rows[name] = [holder, self.seq, now, ttl_s, nonce]
            if self.lose_answer:
                raise PostgresUnavailableError("the connection closed")
            return [{"token": self.seq, "holder": None if before is None else before[0]}]
        if sql == leases.ROW_RENEW:
            self.sent.append("renew")
            name, nonce = args
            row = self.rows.get(name)
            if row is None or row[4] != nonce:
                return []
            row[2] = now
            return [{"?column?": 1}]
        raise AssertionError(f"unexpected statement: {sql}")

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        rows = await self.fetch(sql, *args)
        return rows[0] if rows else None

    async def fetchval(self, sql: str, *args: Any) -> Any:
        assert sql == leases.ROW_HOLDER
        (name,) = args
        return self.rows[name][0] if self.live(name, time.monotonic()) else None

    async def execute(self, sql: str, *args: Any) -> str:
        now = time.monotonic()
        if sql == leases.ROW_RELEASE:
            self.sent.append("release")
            name, nonce = args
            if name in self.rows and self.rows[name][4] == nonce:
                del self.rows[name]
            return "DELETE"
        assert sql == leases.ROW_SWEEP
        self.sent.append("sweep")
        for name, row in list(self.rows.items()):
            if row[2] + row[3] < now - 3600:
                del self.rows[name]
        return "DELETE"


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> _Rows:
    table = _Rows()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", table.fetch)
    monkeypatch.setattr(pg, "fetchrow", table.fetchrow)
    monkeypatch.setattr(pg, "fetchval", table.fetchval)
    monkeypatch.setattr(pg, "execute", table.execute)
    return table


async def test_a_second_taker_gets_the_name_only_after_expiry_with_a_larger_token(
    rows: _Rows,
) -> None:
    first = await leases.take("job", ttl_s=60, row=True)
    assert isinstance(first, leases.RowLease) and first.held and first.token == 1
    assert rows.rows["job"][:2] == [first.holder, 1]
    with pytest.raises(leases.LeaseBusy) as busy:
        await leases.take("job", ttl_s=60, row=True, raise_busy=True)
    assert busy.value.holder == first.holder
    rows.age("job", 61)  # its holder stopped renewing
    second = await leases.take("job", ttl_s=60, row=True)
    assert second is not None and second.token is not None and second.token > first.token
    assert rows.rows["job"][:2] == [second.holder, second.token]


async def test_a_renewal_after_a_takeover_finds_the_lease_lost(rows: _Rows) -> None:
    first = await leases.take("job", ttl_s=60, row=True)
    assert first is not None and await first.renew()
    rows.age("job", 61)
    second = await leases.take("job", ttl_s=60, row=True)
    assert second is not None
    assert not await first.renew()
    # the same holder name taking again does not revive the old lease's renewals
    rows.take_over("job", first.holder)
    assert not await first.renew()


async def test_a_stale_holders_release_deletes_nothing(rows: _Rows) -> None:
    first = await leases.take("job", ttl_s=60, row=True)
    assert first is not None
    rows.age("job", 61)
    second = await leases.take("job", ttl_s=60, row=True, holder=first.holder)
    assert second is not None and second.holder == first.holder
    await first.release()  # the same holder, the older token
    assert rows.rows["job"][:2] == [second.holder, second.token]
    await second.release()
    assert rows.rows == {}


async def test_a_lease_left_to_expire_keeps_its_row_and_a_released_one_sends_once(
    rows: _Rows,
) -> None:
    lease = await leases.take("job", ttl_s=60, row=True)
    assert lease is not None
    lease.let_expire()
    await lease.release()
    assert "job" in rows.rows and "release" not in rows.sent
    other = await leases.take("other", ttl_s=60, row=True)
    assert other is not None
    await other.release()
    await other.release()
    assert rows.sent.count("release") == 1


async def test_a_held_block_is_cancelled_once_its_row_is_taken_over(rows: _Rows) -> None:
    """The renewal timing of a KeeperMap lease: a renewal that finds the row replaced ends
    the block with LeaseLost, and the release that follows leaves the new holder's row."""
    with pytest.raises(leases.LeaseLost):
        async with leases.cluster_lease("job", ttl_s=0.6, row=True) as lease:
            rows.take_over("job", "usurper")
            await asyncio.sleep(5)
    assert rows.rows["job"][:2] == ["usurper", lease.token + 1]


async def test_cluster_leases_and_holding_take_rows(rows: _Rows) -> None:
    async with leases.cluster_leases(["b", "a"], ttl_s=60, row=True) as held:
        assert [lease.name for lease in held] == ["a", "b"]
        assert all(isinstance(lease, leases.RowLease) for lease in held)
        assert rows.rows.keys() == {"a", "b"}
    assert rows.rows == {}
    async with leases.holding("claim", ttl_s=5, row=True) as mine:
        assert mine and "claim" in rows.rows
        async with leases.holding("claim", ttl_s=5, row=True) as again:
            assert not again
    assert rows.rows == {}


async def test_a_take_whose_answer_was_lost_deletes_the_row_it_wrote(rows: _Rows) -> None:
    rows.lose_answer = True
    with pytest.raises(leases.LeaseUnavailable):
        await leases.take("job", ttl_s=60, row=True)
    assert rows.sent == ["take", "release"] and rows.rows == {}


async def test_a_refused_take_sends_no_release(rows: _Rows) -> None:
    first = await leases.take("job", ttl_s=60, row=True)
    assert first is not None
    assert await leases.take("job", ttl_s=60, row=True) is None
    assert rows.sent == ["take", "take"]


async def test_the_holder_reads_see_the_row_until_its_expiry(rows: _Rows) -> None:
    lease = await leases.take("job", ttl_s=60, row=True, holder="me")
    assert lease is not None
    assert await leases.held_by("job", "me", row=True)
    assert not await leases.held_by("job", "other", row=True)
    assert await leases.has_live_holder("job", row=True)
    rows.age("job", 61)
    assert not await leases.held_by("job", "me", row=True)
    assert not await leases.has_live_holder("job", row=True)


async def test_a_row_take_cannot_ask_may_take_over(rows: _Rows) -> None:
    async def never(holder: str) -> bool:
        return False

    with pytest.raises(ValueError):
        await leases.take("job", ttl_s=60, row=True, may_take_over=never)


async def test_the_sweep_deletes_rows_an_hour_past_their_expiry(rows: _Rows) -> None:
    ch = FakeLockTable()
    for name in ("live", "recent", "dead"):
        assert await leases.take(name, ttl_s=60, row=True) is not None
    rows.age("recent", 61)
    rows.age("dead", 60 + 3601)
    assert await leases.sweep_dead_keys(ch) == len(leases.DEAD_KEYS) + 1
    assert rows.rows.keys() == {"live", "recent"}


async def test_clickhouse_only_takes_the_keeper_key_whatever_row_says(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same statements as without `row`, and no Postgres call."""

    async def no_postgres(*a: Any, **k: Any) -> Any:
        raise AssertionError("ClickHouse-only sent a Postgres statement")

    monkeypatch.setattr(pg, "enabled", lambda: False)
    for name in ("fetch", "fetchrow", "fetchval", "execute"):
        monkeypatch.setattr(pg, name, no_postgres)
    plain, asked = FakeLockTable(), FakeLockTable()
    for ch, row in ((plain, False), (asked, True)):
        lease = await leases.take("job", ttl_s=60, ch=ch, holder="me", row=row)
        assert lease is not None and type(lease) is leases.Lease and lease.token is None
        async with leases.holding("claim", ttl_s=5, ch=ch, row=row) as mine:
            assert mine
        assert await leases.held_by("job", "me", ch=ch, row=row)
        assert await leases.has_live_holder("job", ch=ch, row=row)
        await lease.release()
        assert await leases.sweep_dead_keys(ch) == len(leases.DEAD_KEYS)
    assert asked.sql == plain.sql


async def test_forget_rows_after_restore_empties_the_table_and_moves_the_sequence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[str] = []

    class Conn:
        async def execute(self, sql: str, *args: Any) -> str:
            sent.append(sql)
            return "OK"

    @asynccontextmanager
    async def transaction() -> AsyncIterator[Conn]:
        yield Conn()

    monkeypatch.setattr(pg, "transaction", transaction)
    await leases.forget_rows_after_restore()
    assert sent == ["DELETE FROM loom.leases", leases.ROW_TOKENS_PAST_RESTORE]
