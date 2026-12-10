"""The preflight's grant checks against a real server: a user given everything
on loom.* (as the admin SQL grants it) passes every check, the server's
OPTIMIZE, TRUNCATE and SYSTEM REFRESH VIEW included. From 26.9 the ALTER group
holds the global-only ALTER HANDLER, so `CHECK GRANT ALTER ON loom.*` fails for
such a user; the server grants name ALTER TABLE and ALTER VIEW instead. A user
erasure's wait on the spend rollup needs the same SYSTEM REFRESH VIEW that boot
checks."""

from __future__ import annotations

import secrets
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from server.core.ch_names import NamedClient, quote, telemetry_database
from server.core.ch_names import database as database_name
from server.core.schema import preflight
from server.erasure.store import steps_memory
from tests.integration._resources import ch_client_from_env


@pytest.fixture
def scoped_user() -> Iterator[Callable[[str], Any]]:
    """Makes a user holding the given grants on the Loom database, and returns its
    client."""
    admin = ch_client_from_env()
    names: list[str] = []
    users: list[Any] = []

    def make(grants: str) -> Any:
        name = f"preflight_{secrets.token_hex(4)}"
        password = f"Pf-{secrets.token_hex(12)}"
        try:
            admin.command(f"CREATE USER {name} IDENTIFIED BY '{password}'")
        except Exception as e:  # noqa: BLE001 — a login without access management cannot run this
            pytest.skip(f"cannot create users here: {str(e)[:120]}")
        names.append(name)
        admin.command(f"GRANT {grants} ON {quote(database_name())}.* TO {name}")
        user = NamedClient(ch_client_from_env(username=name, password=password, database=""))
        users.append(user)
        return user

    try:
        yield make
    finally:
        for user in users:
            user.close()
        for name in names:
            admin.command(f"DROP USER IF EXISTS {name}")
        admin.close()


def _grant(user: Any, grants: str, database: str) -> None:
    admin = ch_client_from_env()
    try:
        name = str(user.command("SELECT currentUser()"))
        admin.command(f"GRANT {grants} ON {database}.* TO {name}")
    finally:
        admin.close()


@pytest.mark.parametrize("grants", preflight.GRANTS.values())
def test_a_user_with_everything_on_loom_passes(
    scoped_user: Callable[[str], Any], grants: str
) -> None:
    # What the admin SQL grants; Cloud refuses GRANT ALL.
    user = scoped_user("CURRENT GRANTS")
    assert str(user.command(f"CHECK GRANT {grants} ON loom.*")) == "1"


def test_the_telemetry_grants_need_their_own_grant_and_it_covers_them(
    scoped_user: Callable[[str], Any],
) -> None:
    user = scoped_user("CURRENT GRANTS")
    check = f"CHECK GRANT {preflight.TELEMETRY_GRANTS} ON {quote(telemetry_database())}.*"
    # Everything on loom.* is not enough: the migration that creates the
    # database would fail halfway.
    assert str(user.command(check)) == "0"
    _grant(user, "CURRENT GRANTS", quote(telemetry_database()))
    assert str(user.command(check)) == "1"


class _Async:
    """A sync client as the erasure step calls one."""

    def __init__(self, client: Any) -> None:
        self.client = client

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        self.client.command(sql, parameters=params)

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        return next(self.client.query(sql, parameters=params).named_results(), None)


async def test_the_erasure_wait_needs_the_grant_boot_checks(
    scoped_user: Callable[[str], Any],
) -> None:
    server = preflight.GRANTS["server"]
    user = scoped_user(", ".join(g for g in server.split(", ") if g != "SYSTEM REFRESH VIEW"))
    org, uid = f"o-{secrets.token_hex(4)}", f"u-{secrets.token_hex(4)}"
    ch: Any = _Async(user)
    assert preflight._missing(user, server) == "SYSTEM REFRESH VIEW"
    with pytest.raises(steps_memory.RefreshGrantMissing):
        await steps_memory._delete_user_spend(org, uid, ch)
    _grant(user, "SYSTEM REFRESH VIEW", quote(database_name()))
    assert preflight._missing(user, server) == ""
    # A failed latest refresh (730) also lets the step go on; this user spent nothing.
    assert await steps_memory._delete_user_spend(org, uid, ch) == 0
