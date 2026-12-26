"""What a real server answers a guarded insert it refuses, read through Loom's client:
which attempts count as having written nothing (`ch.write_attempts`), and what the table
holds afterwards. A memory version write releases its fences on that count
(`write_fence.checked_write`), and the unit cases script the server's text by hand.

Each case makes a user and a table of its own in the Loom database, sends one insert under
a lease as that user, as a memory version write sends its own, and reads the table back
as the suite's user. A refusal is read on its wording, and the wording is a release's own.
"""

from __future__ import annotations

import secrets
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server.core import ch as ch_mod
from server.core import rmt_carry
from server.core.ch_errors import error_code
from server.core.ch_names import database as database_name
from server.core.ch_names import quote
from server.core.ch_target import connection_kwargs
from tests.integration.test_ch_preflight_grants_live_ch import _Users
from tests.integration.test_ch_preflight_grants_live_ch import users as users  # the fixture

pytestmark = pytest.mark.oldest_clickhouse

_ROW = {"k": "a", "v": "first"}


class _Table:
    """A table of the test's own in the Loom database, read and dropped as the suite's user."""

    def __init__(self, users: _Users) -> None:
        self.admin = users.admin
        name = f"refused_insert_{secrets.token_hex(4)}"
        self.name = f"loom.{name}"  # as Loom's statements name it
        self.stored = f"{quote(database_name())}.{name}"
        self.made = [self.stored]
        self.admin.command(
            f"CREATE TABLE {self.stored} (k String, v String) ENGINE = MergeTree ORDER BY k"
        )

    def read_by_a_view(self) -> None:
        """A materialized view reads each block inserted into the table."""
        target, view = f"{self.stored}_seen", f"{self.stored}_mv"
        self.admin.command(f"CREATE TABLE {target} (k String) ENGINE = MergeTree ORDER BY k")
        self.made.append(target)
        self.admin.command(
            f"CREATE MATERIALIZED VIEW {view} TO {target} AS SELECT k FROM {self.stored}"
        )
        self.made.append(view)

    def rows(self) -> set[tuple[str, str]]:
        return set(self.admin.query(f"SELECT k, v FROM {self.stored}").result_rows)

    def drop(self) -> None:
        """Drop everything made, the view first; a drop that fails keeps none of the rest."""
        ch_mod.describe_cache_clear()
        failed: list[Exception] = []
        for made in reversed(self.made):
            try:
                self.admin.command(f"DROP TABLE IF EXISTS {made} SYNC")
            except Exception as e:  # noqa: BLE001 — the other tables are still dropped
                failed.append(e)
        if failed:
            raise failed[0]


@pytest.fixture
def table(users: _Users) -> Iterator[_Table]:
    made = _Table(users)
    try:
        yield made
    finally:
        made.drop()


def _signs_in(users: _Users, grants: str) -> tuple[str, str]:
    """A user holding `grants` on the Loom database, and a password for it: `_Users`
    keeps the one it made the user with."""
    name, _ = users.make(grants)
    password = f"Ri-{secrets.token_hex(12)}"
    users.admin.command(f"ALTER USER {name} IDENTIFIED BY '{password}'")
    return name, password


@asynccontextmanager
async def _client_as(name: str, password: str) -> AsyncIterator[ch_mod.CHClient]:
    """Loom's client, connected as `name` by its own driver builder. Not through
    `connect()`, whose probes fill process-wide state as the serving user reads it."""
    client = ch_mod.CHClient()
    client._client = await ch_mod._make_driver(
        {**connection_kwargs(), "username": name, "password": password}, connector_limit=4
    )
    try:
        yield client
    finally:
        await client.disconnect()


async def _refused(
    client: ch_mod.CHClient, table: _Table, change: Callable[[], None] | None = None
) -> tuple[ch_mod.WriteAttempts, int | None]:
    """One insert into `table` under a lease, which fails: its tally, and the code of the
    error it raised. `change` is made as the first attempt starts, after the reads the
    client makes for the insert, so the batch is the first request to meet it."""
    changes = iter([change] if change else [])

    def at_the_first_attempt() -> None:
        for made in changes:
            made()

    lease = rmt_carry.under_lease(time.monotonic() + 60)
    with lease, ch_mod.write_attempts() as attempts, pytest.raises(DatabaseError) as raised:
        with ch_mod.checked_attempts(at_the_first_attempt):
            await client.insert(table.name, [dict(_ROW)])
    return attempts, error_code(raised.value)


async def test_an_insert_by_a_user_without_the_insert_grant_wrote_nothing(
    users: _Users, table: _Table
) -> None:
    name, password = _signs_in(users, "SELECT")
    async with _client_as(name, password) as client:
        attempts, code = await _refused(client, table)
    assert code == 497
    assert attempts.started and attempts.none_may_land(), attempts
    assert table.rows() == set()


async def test_an_insert_refused_at_a_views_read_may_have_landed(
    users: _Users, table: _Table
) -> None:
    """The writer holds `INSERT` and not `SELECT`: the view's read of the inserted block is
    refused once the row is in the table."""
    name, password = _signs_in(users, "INSERT")
    table.read_by_a_view()
    async with _client_as(name, password) as client:
        attempts, code = await _refused(client, table)
    assert code == 497
    assert attempts.started and not attempts.none_may_land(), attempts
    assert table.rows() == {(_ROW["k"], _ROW["v"])}


@pytest.mark.parametrize("readonly", [1, 2])
async def test_an_insert_by_a_user_made_read_only_wrote_nothing(
    users: _Users, table: _Table, readonly: int
) -> None:
    """At 1 the server refuses the settings the driver sends with each request; at 2 it
    takes them and refuses the statement."""
    name, password = _signs_in(users, "SELECT, INSERT")

    def read_only() -> None:
        users.admin.command(f"ALTER USER {name} SETTINGS readonly = {readonly}")

    async with _client_as(name, password) as client:
        attempts, code = await _refused(client, table, read_only)
    assert code == 164
    assert attempts.started and attempts.none_may_land(), attempts
    assert table.rows() == set()


async def test_an_insert_after_the_users_password_changed_wrote_nothing(
    users: _Users, table: _Table
) -> None:
    name, password = _signs_in(users, "SELECT, INSERT")

    def another_password() -> None:
        users.admin.command(f"ALTER USER {name} IDENTIFIED BY 'Ri-{secrets.token_hex(12)}'")

    async with _client_as(name, password) as client:
        attempts, code = await _refused(client, table, another_password)
    assert code == 516
    assert attempts.started and attempts.none_may_land(), attempts
    assert table.rows() == set()
