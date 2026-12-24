"""The audit key under the Postgres authority, over a fake Postgres that runs
`server.core.pg_audit_keys`'s statements: nothing reads or writes the table before the
upgrade's copy passed, one `ensure` at a time makes the key, a rotation waits for the same
lock and retires the earlier keys in its transaction, and a key past its grace is blanked in
place with no ClickHouse statement."""

from __future__ import annotations

import asyncio
import contextlib
import functools
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any

import pytest

from server.core import audit_keys, datetimes, mode_steps, pg, pg_audit_keys, secrets_at_rest
from server.core import ch as ch_module
from server.core.audit_keys import AuditKeyUnavailable
from server.settings import settings

REFRESH_S = 30


class Postgres:
    """`loom.audit_keys` keyed by kid, on a clock the test moves."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.ahead = timedelta(0)
        # Cleared while another transaction holds the audit key lock; `waiting` counts the
        # transactions blocked on it.
        self.lock_free = asyncio.Event()
        self.lock_free.set()
        self.waiting = 0
        self.step_open = False
        self.statements: list[str] = []

    def now(self) -> datetime:
        return datetime.now(UTC) + self.ahead

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        assert sql == pg_audit_keys.READ_SQL, sql
        return [
            r | {"server_now": self.now()}
            for r in sorted(self.rows.values(), key=lambda r: (r["activate_at"], r["kid"]))
        ]

    async def fetchval(self, sql: str, *args: Any) -> Any:
        if sql == pg_audit_keys._LOCK:
            return self.lock_free.is_set()
        assert sql == pg_audit_keys.CLOCK_SQL, sql
        return self.now()

    async def execute(self, sql: str, *args: Any) -> str:
        self.statements.append(sql)
        if sql == pg_audit_keys._WAIT_LOCK:
            self.waiting += 1
            await self.lock_free.wait()
            self.waiting -= 1
        elif sql.startswith("INSERT INTO loom.audit_keys"):
            names = [c.strip() for c in pg_audit_keys._COLUMNS.split(",")]
            row = dict(zip(names, args, strict=True))
            assert all(
                v is None or not isinstance(v, datetime) or v.tzinfo for v in row.values()
            ), row
            self.rows[row["kid"]] = row
        elif "SET retired_at" in sql:
            keep, at = args
            for row in self.rows.values():
                if row["retired_at"] is None and row["kid"] != keep:
                    row["retired_at"] = at
        elif "SET sealed_private = ''" in sql:
            for kid in args[0]:
                self.rows[kid]["sealed_private"] = ""
        else:
            raise AssertionError(sql)
        return "UPDATE 1"


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Iterator[Postgres]:
    db = Postgres()

    @contextlib.asynccontextmanager
    async def transaction() -> AsyncIterator[Postgres]:
        yield db

    async def ready(step: str) -> None:
        assert step == audit_keys.STEP
        if db.step_open:
            raise mode_steps.StepOpen(step)

    def no_clickhouse() -> Any:
        raise AssertionError("a ClickHouse statement under the Postgres authority")

    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(settings, "jwt_keyring_refresh_seconds", REFRESH_S)
    monkeypatch.setattr(settings, "jwt_secret", "j" * 40)
    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(pg, "fetch", db.fetch)
    monkeypatch.setattr(pg, "fetchval", db.fetchval)
    monkeypatch.setattr(pg, "execute", db.execute)
    monkeypatch.setattr(mode_steps, "ready", ready)
    monkeypatch.setattr(ch_module, "get_client", no_clickhouse)
    secrets_at_rest._reset_for_tests()
    audit_keys._reset_for_tests()
    yield db
    audit_keys._reset_for_tests()


def _run(coro: Any) -> Any:
    audit_keys._reset_for_tests()
    return asyncio.run(coro)


def test_before_the_copy_passed_nothing_reads_or_writes_the_table(store: Postgres) -> None:
    store.step_open = True
    for call in (
        functools.partial(audit_keys.ensure, keep=()),
        audit_keys.rotate,
        audit_keys.active,
    ):
        with pytest.raises(AuditKeyUnavailable):
            _run(call())
    with pytest.raises(AuditKeyUnavailable):
        _run(audit_keys.sign_note("text\n"))
    assert _run(audit_keys.ready()) is False
    assert store.rows == {} and store.statements == []


def test_ensure_makes_one_key_and_skips_while_another_transaction_holds_the_lock(
    store: Postgres,
) -> None:
    store.lock_free.clear()
    assert _run(audit_keys.ensure(keep=())) is None
    assert store.rows == {}
    store.lock_free.set()
    kid = _run(audit_keys.ensure(keep=()))
    assert list(store.rows) == [kid]
    assert _run(audit_keys.ensure(keep=())) is None
    note = _run(audit_keys.sign_note("text\n"))
    assert audit_keys.verify_note(note, [dict(_run(audit_keys.public_keys()))[kid]])


def test_a_rotation_retires_the_earlier_key_and_its_grace_ends_in_place(store: Postgres) -> None:
    first = _run(audit_keys.ensure(keep=()))
    second = _run(audit_keys.rotate())
    rows = store.rows
    assert rows[second]["activate_at"] - rows[second]["created_at"] == timedelta(
        seconds=2 * REFRESH_S
    )
    assert rows[first]["retired_at"] == rows[second]["activate_at"]
    assert rows[second]["retired_at"] is None
    store.ahead = timedelta(seconds=2 * REFRESH_S + 1)
    assert _run(audit_keys.active()).kid == second
    store.ahead += timedelta(seconds=audit_keys._RETIRED_SIGN_GRACE_S)
    # Kept while the governance journal still signs under it, or could not be read.
    for keep in (None, [first]):
        assert _run(audit_keys.ensure(keep=keep)) is None
        assert rows[first]["sealed_private"]
    store.statements.clear()
    assert _run(audit_keys.ensure(keep=())) is None
    assert store.statements == [
        "UPDATE loom.audit_keys SET sealed_private = '' WHERE kid = ANY($1::text[])"
    ]
    assert rows[first]["sealed_private"] == "" and rows[first]["public_key"]
    assert rows[second]["sealed_private"]


def test_a_rotation_waits_for_the_lock_an_ensure_skips_and_writes_once_it_is_free(
    store: Postgres,
) -> None:
    first = _run(audit_keys.ensure(keep=()))

    async def held_elsewhere() -> None:
        # Bounded, so an `ensure` that waits for the held lock fails the test, not hangs it.
        async with asyncio.timeout(5):
            store.lock_free.clear()
            rotation = asyncio.create_task(audit_keys.rotate())
            await asyncio.sleep(0)
            assert await audit_keys.ensure(keep=()) is None
            assert store.waiting == 1
            assert list(store.rows) == [first] and store.rows[first]["retired_at"] is None
            store.lock_free.set()
            second = await rotation
            assert store.rows[first]["retired_at"] == store.rows[second]["activate_at"]

    _run(held_elsewhere())


def test_a_rotation_before_the_first_key_leaves_ensure_nothing_to_make(store: Postgres) -> None:
    kid = _run(audit_keys.rotate())
    assert _run(audit_keys.ensure(keep=())) is None
    assert list(store.rows) == [kid]
    store.ahead = timedelta(seconds=2 * REFRESH_S + 1)
    assert _run(audit_keys.active()).kid == kid


@pytest.mark.parametrize("ahead_s", [600, -600])
def test_the_first_key_is_stamped_on_the_stores_clock(store: Postgres, ahead_s: int) -> None:
    """An empty table's read has no row to carry the Postgres clock, so the clock is read
    alone: the first key activates at the store's time, and signs at once whether the
    store is ahead of this host or behind it."""
    store.ahead = timedelta(seconds=ahead_s)
    kid = _run(audit_keys.ensure(keep=()))
    [row] = store.rows.values()
    assert abs(row["activate_at"] - store.now()) < timedelta(seconds=5)
    assert _run(audit_keys.active()).kid == kid


@pytest.mark.parametrize("forward", [True, False])
def test_a_wall_clock_step_between_reads_moves_no_key(
    store: Postgres, monkeypatch: pytest.MonkeyPatch, forward: bool
) -> None:
    """Between two reads a view counts the Postgres clock on, so a step of this host's wall
    clock neither starts a waiting key early nor keeps a retired key signing."""
    first = _run(audit_keys.ensure(keep=()))
    second = _run(audit_keys.rotate())
    step = timedelta(seconds=2 * REFRESH_S + 1)
    if not forward:
        store.ahead = step  # the second key signs and the first is retired
    signing = first if forward else second
    moved = step if forward else -step

    class Stepped(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> Stepped:
            return super().now(tz) + moved

    async def read_then_step() -> tuple[str, str]:
        before = (await audit_keys.active()).kid
        # This host's wall clock steps past the rotation, or back before it.
        monkeypatch.setattr(datetimes, "datetime", Stepped)
        return before, (await audit_keys.active()).kid

    assert _run(read_then_step()) == (signing, signing)
