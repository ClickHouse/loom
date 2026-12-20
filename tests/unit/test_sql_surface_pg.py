"""The SQL surface under the Postgres authority (`server.insights.app.sql_surface_pg`): a
boot that finds the source views pointed or closed reads one catalog row set and takes no
lock; `loom migrate` gives the surface its own Postgres role, by SCRAM verifier, a named
collection, three PostgreSQL-engine tables and the views' Postgres bodies, in that order;
any failure closes both source views and is answered, not raised. ClickHouse-only sends
nothing."""

from __future__ import annotations

import base64
import hashlib
import hmac
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core import ch as core_ch
from server.core import pg
from server.insights.app import sql_surface_pg as app
from server.insights.domain import analysis as boundary
from server.insights.domain import sql_surface as surface
from server.insights.domain import sql_surface_pg as surface_pg
from server.insights.store import sql_surface_pg as store
from server.settings import settings
from tests.unit.ch_fake import RecordingCH, server_error

DEPLOYMENT = "0123456789ab-cdef-0123-4567-89abcdef0123"
ROLE = "loom_sql_surface_0123456789abcdef"
PASSWORD = "drawn" * 8
NAME = "loom_sql_surface"
_VIEWS = ("loom.sql_surface_link SELECT", "loom.sql_surface_restricted SELECT")
GOOD_ROLE = {
    "conn_limit": 32,
    "config": ["statement_timeout=30s", "transaction_timeout=60s"],
    "privileges": ["loom USAGE", *_VIEWS, "loom.sql_surface_scope SELECT"],
    "member_of": [],
    "attributes": [],
    "granted_by_others": [],
    "made": [],
    "admin_option": True,
}
# The end of role_problem's `it holds ...`: what the role should hold.
_BEYOND = "beyond USAGE on schema loom and SELECT on the three views"
# SELECT on the scope view with the grant option, which lets the role grant the view on.
_SCOPE_OPTION = "loom.sql_surface_scope SELECT WITH GRANT OPTION"
# A column grant the role made through that option, which the option's revoke leaves, and
# what role_problem says of it.
_MADE = "loom.sql_surface_scope.user_name SELECT to PUBLIC"
# The owner's step, which clears the grants whatever the role holds on the table.
_OWNERS_STEP = (
    "for each grant, the owner of the table grants the role that privilege on the column WITH "
    "GRANT OPTION, then revokes it from the role with CASCADE"
)
_GRANTED = f"it granted {_MADE}; {_OWNERS_STEP}"
# The column option another role may give the role, which the owner's step leaves, and what
# role_problem says of it.
_COLUMN_OPTION = "loom.sql_surface_scope.user_name SELECT WITH GRANT OPTION"
_BY_DBADM = f"it holds {_COLUMN_OPTION} (granted by dbadm, who revokes it), {_BEYOND}"
NO_ROW = f"WHERE user_name = '{surface_pg.NO_USER}'"
OPEN = app.Verdict()
ON_CLICKHOUSE = {
    surface_pg.SCOPE: "SELECT user_name, org, namespace FROM loom.sql_access FINAL WHERE granted",
    surface_pg.RESTRICTED: "SELECT org, namespace FROM loom.namespaces FINAL",
}


def _pointed(split: tuple[int, int] = (1, 32)) -> list[dict[str, Any]]:
    """The catalog's rows once the views read Postgres, the tables' pools made for `split`
    (replicas, limit)."""
    rows = [
        {"name": surface_pg.SCOPE, "engine_full": "", "as_select": surface_pg.scope_sql("loom")},
        {
            "name": surface_pg.RESTRICTED,
            "engine_full": "",
            "as_select": surface_pg.restricted_sql("loom"),
        },
    ]
    rows += [
        {
            "name": t,
            "engine_full": surface_pg.engine_full(NAME, t),
            "as_select": "",
            "comment": surface_pg.split_comment(surface_pg.Split(*split)),
        }
        for t in surface_pg.TABLES
    ]
    return rows


def _views(bodies: dict[str, str]) -> list[dict[str, Any]]:
    return [{"name": n, "engine_full": "", "as_select": b} for n, b in bodies.items()]


@dataclass
class _CH(RecordingCH):
    """Records, for each execute, its settings and whether it ran out of the capture."""

    hidden: list[tuple[str, Any, bool]] = field(default_factory=list)
    # Statements ClickHouse refuses to this user, as without access management, and the
    # error it refuses them with.
    denied: tuple[str, ...] = ()
    refusal: Exception = field(
        default_factory=lambda: server_error("Not enough privileges", code=497)
    )
    disconnected: bool = False

    async def execute(self, sql: str, params: Any = None, settings: Any = None, **kw: Any) -> None:
        self.hidden.append((sql, settings, core_ch._uncaptured_var.get()))
        await super().execute(sql, params, settings, **kw)
        if sql.startswith(self.denied or ("\0",)):
            raise self.refusal

    async def disconnect(self) -> None:
        self.disconnected = True

    def executed(self) -> list[str]:
        return [s.sql for s in self.calls if s.kind == "execute"]

    async def raw_bytes(self, sql: str, params: Any = None, **kw: Any) -> bytes:
        """CHECK GRANT's unnamed column, as text."""
        rows = self._read("raw_bytes", sql, params)
        return str(next(iter(rows[0].values()))).encode() if rows else b""


class _Conn:
    """The migration session: the authority row, the role's catalogs and every statement
    sent, in order."""

    def __init__(
        self,
        *,
        deployment: str | None = DEPLOYMENT,
        superuser: bool = False,
        createrole: bool = True,
        roles: Any = None,
    ) -> None:
        self.deployment = deployment
        # Loom's own role.
        self.superuser = superuser
        self.createrole = createrole
        # role_state's answers, one per read: the role before the run, then after.
        self.roles = list(roles) if roles is not None else [None, GOOD_ROLE]
        self.sent: list[str] = []

    async def fetchval(self, sql: str, *args: Any) -> Any:
        assert "server_version_num" in sql, sql
        return 170000

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        if sql == store._LOOM_ROLE:
            return {"name": "loom", "rolsuper": self.superuser, "rolcreaterole": self.createrole}
        assert sql == store._ROLE and args == (ROLE,), sql
        return self.roles.pop(0) if len(self.roles) > 1 else self.roles[0]

    async def execute(self, sql: str, *args: Any) -> str:
        self.sent.append(sql)
        return "OK"

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        yield


@pytest.fixture
def postgres(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """The Postgres mode with `store.locked` handing out `state['conn']`, and each lock
    taken logged in `state['locks']`."""
    state: dict[str, Any] = {"conn": _Conn(), "locks": [], "read": "", "hosts": []}

    @asynccontextmanager
    async def locked(*, wait: bool) -> AsyncIterator[Any]:
        state["locks"].append(wait)
        yield state["conn"]

    async def deployment_id() -> str:
        return state["conn"].deployment or ""

    def read_views(user: str, password: str, host: str) -> str:
        assert user == surface_pg.probe_user(DEPLOYMENT)
        state["hosts"].append(host)
        return str(state["read"]) if not host else ""

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(store, "locked", locked)
    monkeypatch.setattr(app.pg_profile, "deployment_id", deployment_id)
    monkeypatch.setattr(app, "_read_views", read_views)
    monkeypatch.setattr(app, "_closed", None)
    monkeypatch.setattr(surface_pg, "draw_password", lambda: PASSWORD)
    monkeypatch.setattr(settings, "storage", "clickhouse")
    monkeypatch.setattr(settings, "ch_database", "loom")
    monkeypatch.setattr(settings, "ch_replicated_mergetree", False)
    monkeypatch.setattr(settings, "ch_analyst_host", "")
    monkeypatch.setattr(settings, "ch_profile_analyst", "")
    monkeypatch.setattr(settings, "pg_dsn", "postgresql://loom:secret@pg.internal:5433/loomdb")
    monkeypatch.setattr(settings, "sql_surface_pg_connections", 32)
    monkeypatch.setattr(settings, "sql_surface_pg_host", "")
    monkeypatch.setattr(settings, "sql_surface_pg_password", "")
    monkeypatch.setattr(settings, "sql_surface_pg_ca_pem", "")
    yield state


def _fresh(
    *,
    tables: Any = None,
    storage: Any = None,
    engine: str = "Atomic",
    read: Any = None,
    times: int | None = None,
) -> _CH:
    """A ClickHouse with the views on ClickHouse; `read` answers the tables' first `times`
    reads (every read for None)."""
    ch = _CH()
    ch.on("FROM system.tables", _views(ON_CLICKHOUSE) if tables is None else tables)
    ch.on("FROM system.databases", [{"engine": engine}])
    ch.on("named_collections_storage.type", storage or [{"host": "ch1", "storage": "local"}])
    ch.on("FROM system.users", [{"n": 0}])
    if read is not None:
        ch.on(NO_ROW, read, times=times)
    ch.on(NO_ROW, [{"n": 0}])
    ch.on("loom.sql_surface_link_pg", [{"n": 0}])
    return ch


# -- ClickHouse-only and the boot's fast path ----------------------------------------------


async def test_clickhouse_only_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = RecordingCH()
    assert await app.point(ch, rotate=True) == OPEN
    assert await app.doctor_checks(ch) == []
    await app.refresh(ch)
    assert ch.calls == [] and app.closed() is None


async def test_chdb_sends_nothing(
    postgres: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "storage", "chdb")
    ch = RecordingCH()
    assert await app.point(ch, rotate=True) == OPEN
    await app.refresh(ch)
    assert ch.calls == [] and postgres["locks"] == []


async def test_a_boot_that_finds_the_views_pointed_reads_the_catalog_once(
    postgres: dict[str, Any],
) -> None:
    ch = _CH().on("FROM system.tables", _pointed())
    assert await app.point(ch, rotate=False) == OPEN
    assert len(ch.calls) == 1 and postgres["locks"] == []
    assert app.closed() == ""


async def test_a_boot_that_finds_the_scope_closed_does_not_try_again(
    postgres: dict[str, Any],
) -> None:
    closed = {**ON_CLICKHOUSE, surface_pg.SCOPE: surface_pg.CLOSED_SCOPE}
    ch = _CH().on("FROM system.tables", _views(closed))
    assert await app.point(ch, rotate=False) == app.Verdict(closed=app.CLOSED_EARLIER)
    assert len(ch.calls) == 1 and postgres["locks"] == []
    assert app.closed() == app.CLOSED_EARLIER


async def test_a_boot_that_finds_a_table_missing_provisions_again(
    postgres: dict[str, Any],
) -> None:
    """A restore that brings the views back without the tables they read."""
    ch = _fresh(tables=[r for r in _pointed() if r["name"] != surface_pg.LINK_TABLE])
    postgres["conn"] = _Conn(roles=[GOOD_ROLE])
    assert await app.point(ch, rotate=False) == OPEN
    assert postgres["locks"] == [True]
    assert sum("CREATE OR REPLACE TABLE" in s for s in ch.executed()) == 3


async def test_a_boot_that_waited_for_another_run_finds_nothing_to_do(
    postgres: dict[str, Any],
) -> None:
    """Two boots at once: the second reads the views again once it holds the lock, and
    finds them pointed by the first."""
    ch = _CH()
    ch.on("FROM system.tables", _views(ON_CLICKHOUSE), times=1)
    ch.on("FROM system.tables", _pointed())
    assert await app.point(ch, rotate=False) == OPEN
    assert postgres["locks"] == [True]
    assert ch.executed() == [] and postgres["conn"].sent == []


async def test_before_the_first_boot_records_the_deployment_the_views_stay(
    postgres: dict[str, Any],
) -> None:
    postgres["conn"] = _Conn(deployment=None)
    ch = _fresh()
    assert await app.point(ch, rotate=True) == app.Verdict(unpointed=app.UNRECORDED)
    assert ch.executed() == [] and postgres["conn"].sent == []
    assert app.closed() is None


async def test_below_the_migration_that_makes_the_views_nothing_is_pointed(
    postgres: dict[str, Any],
) -> None:
    """`loom migrate --target` below the file that makes them."""
    ch = _fresh(tables=[])
    assert await app.point(ch, rotate=True) == app.Verdict(unpointed=app.NOT_MADE)
    assert ch.executed() == [] and postgres["locks"] == []
    assert app.closed() is None


async def test_each_beat_follows_a_migrate_run_elsewhere(postgres: dict[str, Any]) -> None:
    """A process's health follows the catalog, not only its own boot's run."""
    closed = {**ON_CLICKHOUSE, surface_pg.SCOPE: surface_pg.CLOSED_SCOPE}
    ch = _CH().on("FROM system.tables", _pointed(), times=1)
    ch.on("FROM system.tables", _views(closed), times=1)
    ch.on("FROM system.tables", _pointed())
    assert await app.point(ch, rotate=False) == OPEN and app.closed() == ""
    await app.refresh(ch)
    assert app.closed() == app.CLOSED_EARLIER
    await app.refresh(ch)
    assert app.closed() == ""
    assert ch.executed() == [] and postgres["locks"] == []


async def test_a_beat_keeps_its_own_runs_reason_and_its_last_reading_on_a_failed_read(
    postgres: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    closed = {**ON_CLICKHOUSE, surface_pg.SCOPE: surface_pg.CLOSED_SCOPE}

    def down(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise server_error("Connection refused", code=210)

    ch = _CH().on("FROM system.tables", _views(closed), times=1)
    ch.on("FROM system.tables", down)
    monkeypatch.setattr(app, "_closed", "the CA file LOOM_PG_DSN names could not be read")
    await app.refresh(ch)
    assert app.closed() == "the CA file LOOM_PG_DSN names could not be read"
    await app.refresh(ch)
    assert app.closed() == "the CA file LOOM_PG_DSN names could not be read"


async def test_the_beat_rereads_the_surface_after_the_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server import boot
    from server.workers import leader

    ran: list[str] = []

    async def protect(ch: Any) -> None:
        ran.append("protection")

    async def holder(ch: Any) -> None:
        ran.append("lease")

    async def refresh(ch: Any) -> None:
        ran.append("surface")

    monkeypatch.setattr(boot, "require_session_protection", protect)
    monkeypatch.setattr(leader, "read_holder", holder)
    monkeypatch.setattr(app, "refresh", refresh)
    await boot.refresh_instance_state(object())
    assert ran == ["protection", "lease", "surface"]


# -- provisioning --------------------------------------------------------------------------


async def test_provisioning_makes_the_role_then_the_collection_tables_and_views(
    postgres: dict[str, Any],
) -> None:
    ch = _fresh()
    assert await app.point(ch, rotate=True) == OPEN
    sent = postgres["conn"].sent
    assert sent[0].startswith(f"CREATE ROLE {ROLE} LOGIN NOINHERIT CONNECTION LIMIT 32 PASSWORD ")
    assert "'SCRAM-SHA-256$4096:" in sent[0]
    assert sent[1:] == surface_pg.role_spec_sql(ROLE, 32, 170000)
    assert not [s for s in sent if PASSWORD in s]
    executed = ch.executed()
    assert executed[0].startswith(f"CREATE NAMED COLLECTION IF NOT EXISTS `{NAME}` AS ")
    assert f"password = '{PASSWORD}'" in executed[0] and f"user = '{ROLE}'" in executed[0]
    assert "host = 'pg.internal'" in executed[0] and "port = 5433" in executed[0]
    assert "database = 'loomdb'" in executed[0]
    assert "postgresql_connection_pool_size = 10" in executed[0]
    assert executed[1].startswith(f"ALTER NAMED COLLECTION `{NAME}` SET host = ")
    assert "database = 'loomdb'" in executed[1] and f"user = '{ROLE}'" in executed[1]
    assert [s.split(" (")[0] for s in executed[2:5]] == [
        f"CREATE OR REPLACE TABLE loom.{t}" for t in surface_pg.TABLES
    ]
    assert all(
        s.endswith(" COMMENT 'pools split for replicas: 1 under limit: 32'") for s in executed[2:5]
    )
    assert executed[5] == surface_pg.restricted_sql("loom")
    assert executed[6] == surface_pg.scope_sql("loom")
    probe = surface_pg.probe_user(DEPLOYMENT)
    assert any(s.startswith(f"CREATE USER `{probe}`") for s in executed[7:])
    for sql in executed:
        assert "OR REPLACE NAMED COLLECTION" not in sql and "ON CLUSTER" not in sql
    # Every statement that can carry a password stays out of the logs and the capture.
    for sql, sent_settings, hidden in ch.hidden:
        assert sent_settings == boundary.LOG_TEXT_CUT and hidden, sql
    assert app.closed() == ""


async def test_a_rotation_alters_the_existing_roles_password(postgres: dict[str, Any]) -> None:
    postgres["conn"] = _Conn(roles=[GOOD_ROLE])
    assert await app.point(_fresh(tables=_pointed()), rotate=True) == OPEN
    first = postgres["conn"].sent[0]
    assert first.startswith(f"ALTER ROLE {ROLE} PASSWORD 'SCRAM-SHA-256$4096:")


async def test_without_createrole_or_a_password_the_views_close_and_name_the_admin_sql(
    postgres: dict[str, Any],
) -> None:
    postgres["conn"] = _Conn(createrole=False)
    ch = _fresh()
    reason = (await app.point(ch, rotate=True)).closed
    admin = surface_pg.admin_role_sql(ROLE, 32, 170000, exists=False)
    assert admin[0] == (
        f"CREATE ROLE {ROLE} LOGIN NOINHERIT CONNECTION LIMIT 32 PASSWORD '<password>'"
    )
    assert admin[1:] == surface_pg.role_access_sql(ROLE, 170000)
    assert "; ".join(admin) in reason
    assert f"ALTER ROLE {ROLE} SET statement_timeout = '30s'" in reason
    assert "LOOM_SQL_SURFACE_PG_PASSWORD" in reason
    assert ch.executed() == surface_pg.closed_sql("loom")
    assert postgres["conn"].sent == [] and app.closed() == reason


_CANNOT_CREATE = "Loom's Postgres role cannot create roles"
_NO_ADMIN = "Loom's Postgres role lacks the ADMIN option on the surface's role"
# The grant that lets Loom's role, holding CREATEROLE, alter the role, and the step that
# leads the admin's steps when the ADMIN option is all it lacks.
_GRANT = f"GRANT {ROLE} TO loom WITH ADMIN OPTION, INHERIT FALSE, SET FALSE"
_LEAD = f"an admin runs {_GRANT}, then run `loom migrate`; or "


@pytest.mark.parametrize(
    ("createrole", "admin_option", "why", "lead"),
    [
        (False, True, _CANNOT_CREATE, ""),
        # Postgres 16 and newer: CREATEROLE alters another role only with the ADMIN option,
        # which the admin may grant instead, so that the role stays Loom's.
        (True, False, _NO_ADMIN, _LEAD),
    ],
)
async def test_when_loom_may_not_alter_the_role_the_setup_names_the_admins_steps(
    postgres: dict[str, Any], createrole: bool, admin_option: bool, why: str, lead: str
) -> None:
    """A role that exists is not made again: the admin's steps give it a password and set it
    as `loom migrate` would, led by the grant that keeps the role Loom's when the ADMIN
    option is all Loom's role lacks."""
    role = {**GOOD_ROLE, "admin_option": admin_option}
    postgres["conn"] = _Conn(createrole=createrole, roles=[role])
    reason = (await app.point(_fresh(), rotate=True)).closed
    assert reason.startswith(
        f"LOOM_SQL_SURFACE_PG_PASSWORD is unset and {why}: {lead}an admin runs ALTER ROLE "
    )
    admin = surface_pg.admin_role_sql(ROLE, 32, 170000, exists=True)
    assert admin == [
        f"ALTER ROLE {ROLE} PASSWORD '<password>'",
        *surface_pg.role_spec_sql(ROLE, 32, 170000),
    ]
    assert "; ".join(admin) in reason and "CREATE ROLE" not in reason
    assert postgres["conn"].sent == []


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        # Postgres lets only a superuser alter a superuser, so altering it would fail on
        # Postgres's error rather than this refusal.
        ({"attributes": ["SUPERUSER"]}, "it holds SUPERUSER"),
        ({"member_of": ["pg_read_all_data"]}, "it is a member of pg_read_all_data"),
        (
            {
                "privileges": [*GOOD_ROLE["privileges"], "loom.sql_access.org SELECT"],
                "granted_by_others": [["loom.sql_access.org SELECT", "g"]],
            },
            f"it holds loom.sql_access.org SELECT (granted by g, who revokes it), {_BEYOND}",
        ),
        # Another role's grant option on a view, which the owner's revoke leaves.
        (
            {
                "privileges": [*GOOD_ROLE["privileges"], _SCOPE_OPTION],
                "granted_by_others": [[_SCOPE_OPTION, "g"]],
            },
            f"it holds {_SCOPE_OPTION} (granted by g, who revokes it), {_BEYOND}",
        ),
        ({"made": [_MADE]}, _GRANTED),
        (
            {
                "privileges": [*GOOD_ROLE["privileges"], _COLUMN_OPTION],
                "granted_by_others": [[_COLUMN_OPTION, "dbadm"]],
                "made": [_MADE],
            },
            _BY_DBADM,
        ),
        (
            {"privileges": [*GOOD_ROLE["privileges"], "ownership of schema x"]},
            f"it holds ownership of schema x, {_BEYOND}",
        ),
    ],
)
@pytest.mark.parametrize("admin_option", [True, False])
async def test_a_role_holding_what_migrate_leaves_is_refused_before_it_is_altered(
    postgres: dict[str, Any], change: dict[str, Any], problem: str, admin_option: bool
) -> None:
    """The setup would refuse the role after altering it: it sends nothing to Postgres and
    names the admin who fixes it. When Loom's role also lacks the ADMIN option on it, the
    refusal names both, so that one run gives the admin everything to fix."""
    role = {**GOOD_ROLE, "admin_option": admin_option, **change}
    postgres["conn"] = _Conn(roles=[role])
    ch = _fresh()
    reason = (await app.point(ch, rotate=True)).closed
    found = f"the Postgres role {ROLE}: {problem}: an admin fixes it"
    steps = "; ".join(surface_pg.admin_role_sql(ROLE, 32, 170000, exists=True))
    assert reason == (
        f"{found}, then run `loom migrate`"
        if admin_option
        else f"{found}; LOOM_SQL_SURFACE_PG_PASSWORD is unset and {_NO_ADMIN}: {_LEAD}an "
        f"admin runs {steps}; then set LOOM_SQL_SURFACE_PG_PASSWORD to that password and run "
        "`loom migrate`"
    )
    assert postgres["conn"].sent == []
    assert ch.executed() == surface_pg.closed_sql("loom")


async def test_a_superuser_sets_the_role_up_without_createrole(postgres: dict[str, Any]) -> None:
    postgres["conn"] = _Conn(superuser=True, createrole=False)
    assert await app.point(_fresh(), rotate=True) == OPEN
    assert postgres["conn"].sent[0].startswith(f"CREATE ROLE {ROLE} LOGIN NOINHERIT")


async def test_an_admins_role_is_checked_and_never_altered(
    postgres: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "sql_surface_pg_password", "the admin's")
    wide = {**GOOD_ROLE, "privileges": [*GOOD_ROLE["privileges"], "loom.sql_access SELECT"]}
    postgres["conn"] = _Conn(roles=[wide])
    ch = _fresh()
    reason = (await app.point(ch, rotate=True)).closed
    assert reason == f"the Postgres role {ROLE}: it holds loom.sql_access SELECT, {_BEYOND}"
    assert postgres["conn"].sent == []
    assert ch.executed() == surface_pg.closed_sql("loom")


async def test_a_replicated_clickhouse_needs_shared_collection_storage(
    postgres: dict[str, Any],
) -> None:
    storage = [{"host": "ch1", "storage": "keeper"}, {"host": "ch2", "storage": "local"}]
    ch = _fresh(engine="Replicated", storage=storage)
    reason = (await app.point(ch, rotate=True)).closed
    assert reason.endswith("these replicas keep theirs apart: ch2 (local)")
    assert not [s for s in ch.executed() if "NAMED COLLECTION" in s]
    assert postgres["conn"].sent == []  # nor is the role given a password it cannot use


async def test_a_replicated_clickhouse_shares_the_pool_across_its_replicas(
    postgres: dict[str, Any],
) -> None:
    storage = [{"host": f"ch{i}", "storage": "keeper"} for i in range(4)]
    ch = _fresh(engine="Replicated", storage=storage)
    assert await app.point(ch, rotate=True) == OPEN
    assert "postgresql_connection_pool_size = 2" in ch.executed()[0]
    assert all("clusterAllReplicas" in s.sql for s in ch.statements(NO_ROW))
    made = [s for s in ch.executed() if s.startswith("CREATE OR REPLACE TABLE")]
    assert all(s.endswith(" COMMENT 'pools split for replicas: 4 under limit: 32'") for s in made)


async def test_a_limit_that_leaves_a_pool_no_connection_closes_the_surface_unwritten(
    postgres: dict[str, Any],
) -> None:
    """11 replicas build 33 pools, past the limit of 32: the setup names the limit to set
    before it writes the role, the collection or a table."""
    storage = [{"host": f"ch{i}", "storage": "keeper"} for i in range(11)]
    ch = _fresh(engine="Replicated", storage=storage)
    reason = (await app.point(ch, rotate=True)).closed
    assert reason == (
        "LOOM_SQL_SURFACE_PG_CONNECTIONS 32 cannot give a connection to each of the 33 pools "
        "of 11 ClickHouse replica(s), one per table: raise it to at least 33 and run "
        "`loom migrate`"
    )
    assert ch.executed() == surface_pg.closed_sql("loom")
    assert postgres["conn"].sent == []


def _waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The retries' sleeps, recorded instead of slept."""
    waits: list[float] = []

    async def wait(s: float) -> None:
        waits.append(s)

    monkeypatch.setattr(app.asyncio, "sleep", wait)
    return waits


def _failed_connections(*messages: str) -> Any:
    """A table read that fails with ClickHouse's code for a failed Postgres connection,
    carrying each message in turn and the last one from then on."""
    left = list(messages)

    def read(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise server_error(left.pop(0) if len(left) > 1 else left[0], code=614)

    return read


# A refused password as Postgres words it under lc_messages=de_DE.UTF-8.
_OLD_PASSWORD = f"FATAL:  Passwort-Authentifizierung für Benutzer »{ROLE}« fehlgeschlagen"
_REPLICAS = [{"host": f"ch{i}", "storage": "keeper"} for i in range(2)]


async def test_a_replica_still_on_the_old_password_gets_the_tables_again(
    postgres: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A replica that applied the re-created table before the collection's change reached it
    logs in with the old password, refused in whatever language Postgres speaks: the tables
    are made again, 5 s apart."""
    waits = _waits(monkeypatch)
    read = _failed_connections(_OLD_PASSWORD)
    ch = _fresh(engine="Replicated", storage=_REPLICAS, read=read, times=2)
    assert await app.point(ch, rotate=True) == OPEN
    made = [s for s in ch.executed() if s.startswith("CREATE OR REPLACE TABLE")]
    assert len(made) == 3 * len(surface_pg.TABLES)
    assert waits == [5.0, 5.0]


async def test_a_replica_that_fails_every_attempt_closes_the_surface_with_the_last_error(
    postgres: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Any failed connection may be a replica the collection's change has not reached, so a
    replica that cannot reach Postgres is reported on the third read, by its last error."""
    waits = _waits(monkeypatch)
    read = _failed_connections(_OLD_PASSWORD, _OLD_PASSWORD, "Connection to `nowhere:5432` failed")
    ch = _fresh(engine="Replicated", storage=_REPLICAS, read=read)
    reason = (await app.point(ch, rotate=True)).closed
    assert "nowhere:5432" in reason and "Passwort" not in reason
    made = [s for s in ch.executed() if s.startswith("CREATE OR REPLACE TABLE")]
    assert len(made) == app._ATTEMPTS * len(surface_pg.TABLES)
    assert waits == [5.0, 5.0]
    assert ch.executed()[-2:] == surface_pg.closed_sql("loom")


@pytest.mark.parametrize(
    ("engine", "storage", "code", "message"),
    [
        ("Atomic", None, 614, _OLD_PASSWORD),
        ("Replicated", _REPLICAS, 497, "Not enough privileges"),
    ],
    ids=["one-server", "replica-denied"],
)
async def test_a_read_that_fails_closes_the_views_at_once(
    postgres: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    engine: str,
    storage: Any,
    code: int,
    message: str,
) -> None:
    """Only a replica's failed connection to Postgres is tried again: one server holds the
    collection it was just given, and no other error comes from a collection on its way."""
    waits = _waits(monkeypatch)

    def read(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise server_error(message, code=code)

    ch = _fresh(engine=engine, storage=storage, read=read)
    assert message in (await app.point(ch, rotate=True)).closed
    executed = ch.executed()
    made = [s for s in executed if s.startswith("CREATE OR REPLACE TABLE")]
    assert len(made) == len(surface_pg.TABLES) and waits == []
    assert executed[-2:] == surface_pg.closed_sql("loom")
    assert surface_pg.scope_sql("loom") not in executed


def _analyst_compute(
    monkeypatch: pytest.MonkeyPatch,
    analyst: _CH | None = None,
    *,
    storage: Any = None,
    read: Any = None,
) -> _CH:
    """Send SQL clients to LOOM_CH_ANALYST_HOST's compute, served by `analyst`: by default
    two replicas on the serving compute's storage, whose reads of the tables `read`
    answers."""
    if analyst is None:
        analyst = _CH()
        analyst.on("FROM system.databases", [{"engine": "Replicated"}])
        replicas = [{"host": f"an{i}", "storage": "keeper"} for i in range(2)]
        analyst.on("named_collections_storage.type", storage or replicas)
        if read is not None:
            analyst.on(NO_ROW, read)
        analyst.on(NO_ROW, [{"n": 0}])
        analyst.on("loom.sql_surface_link_pg", [{"n": 0}])

    async def connected(host: str) -> _CH:
        return analyst

    monkeypatch.setattr(settings, "ch_analyst_host", "analyst.internal")
    monkeypatch.setattr(app, "_analyst", connected)
    return analyst


async def test_the_analyst_compute_shares_the_pool_and_is_read_and_probed(
    postgres: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """SQL clients go to LOOM_CH_ANALYST_HOST's compute, whose replicas build pools of their
    own from the shared tables: the role's limit is split over both computes' replicas, and
    each compute reads the tables and the probe's views."""
    analyst = _analyst_compute(monkeypatch)
    ch = _fresh(engine="Replicated", storage=_REPLICAS)
    assert await app.point(ch, rotate=True) == OPEN
    assert "postgresql_connection_pool_size = 2" in ch.executed()[0]
    reads = analyst.statements("FROM clusterAllReplicas('default', loom.sql_surface_")
    assert len(reads) == len(surface_pg.TABLES)
    assert analyst.executed() == []  # every write goes to the serving compute
    assert sorted(postgres["hosts"]) == ["", "analyst.internal"]  # read side by side
    assert analyst.disconnected


async def test_the_analyst_compute_is_held_to_what_the_serving_one_is(
    postgres: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its replicas' collection storage, its reads of the tables and the probe's read there
    each close the surface, as the serving compute's do."""
    storage = [{"host": "ch0", "storage": "keeper"}]
    _analyst_compute(monkeypatch, storage=[{"host": "an0", "storage": "local"}])
    ch = _fresh(engine="Replicated", storage=storage)
    reason = (await app.point(ch, rotate=True)).closed
    assert reason.endswith("these replicas keep theirs apart: an0 (local)")
    assert postgres["conn"].sent == []

    waits = _waits(monkeypatch)
    unreachable = _failed_connections("Connection to `pg.internal:5433` failed")
    analyst = _analyst_compute(monkeypatch, read=unreachable)
    ch = _fresh(engine="Replicated", storage=storage)
    assert "pg.internal:5433" in (await app.point(ch, rotate=True)).closed
    assert waits == [5.0, 5.0]
    assert ch.executed()[-2:] == surface_pg.closed_sql("loom") and analyst.disconnected

    _analyst_compute(monkeypatch)
    monkeypatch.setattr(app, "_read_views", lambda user, pw, host: "refused" if host else "")
    reason = (await app.point(_fresh(engine="Replicated", storage=storage), rotate=True)).closed
    assert reason == "a SQL user of the surface could not read the views: refused"


async def test_an_analyst_compute_that_does_not_answer_closes_the_surface_by_its_setting(
    postgres: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing retries the setup, so the reason names the cause and the command to run."""
    _refused(monkeypatch)
    ch = _fresh()
    reason = (await app.point(ch, rotate=True)).closed
    assert reason == (
        "Loom could not connect to LOOM_CH_ANALYST_HOST (analyst.internal): Connection "
        "refused; run `loom migrate` once it answers"
    )
    assert ch.executed() == surface_pg.closed_sql("loom")
    assert postgres["conn"].sent == []


def _refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """LOOM_CH_ANALYST_HOST names a host that refuses the connection."""

    async def refused(self: Any) -> None:
        raise ConnectionRefusedError("Connection refused")

    monkeypatch.setattr(settings, "ch_analyst_host", "analyst.internal")
    monkeypatch.setattr(core_ch.AnalystCHClient, "connect", refused)


async def test_without_access_management_the_probe_is_skipped_and_the_surface_opens(
    postgres: dict[str, Any],
) -> None:
    ch = _fresh()
    ch.denied = ("CREATE SETTINGS PROFILE",)
    verdict = await app.point(ch, rotate=True)
    assert verdict.unprobed.endswith("lacks access management, as `loom sql-access` needs")
    assert not verdict.closed
    assert ch.executed()[-1].startswith("CREATE SETTINGS PROFILE")
    assert surface_pg.scope_sql("loom") in ch.executed()
    assert app.closed() == ""


async def test_the_probe_writes_the_profiles_as_a_grant_does(
    postgres: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each setup rewrites both profiles, so it keeps the operator's profile inherited."""
    monkeypatch.setattr(settings, "ch_profile_analyst", "analyst_work")
    ch = _fresh()
    assert await app.point(ch, rotate=True) == OPEN
    profiles = ("CREATE SETTINGS PROFILE", "ALTER SETTINGS PROFILE")
    written = [s for s in ch.executed() if s.startswith(profiles)]
    assert len(written) == 2 * len(surface.PROFILES)
    assert all("SETTINGS INHERIT 'analyst_work', " in s for s in written)


async def test_a_missing_operator_profile_skips_the_probe_and_names_its_setting(
    postgres: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """As under ClickHouse-only, where it fails only the next grant, the SQL users keep
    reading through the profiles they hold."""
    monkeypatch.setattr(settings, "ch_profile_analyst", "analyst_work")
    ch = _fresh()
    ch.denied = ("CREATE SETTINGS PROFILE",)
    ch.refusal = server_error(
        "There is no settings profile `analyst_work` in `user directories`", code=180
    )
    verdict = await app.point(ch, rotate=True)
    assert verdict == app.Verdict(unprobed=app.NO_OPERATOR_PROFILE)
    assert "LOOM_CH_PROFILE_ANALYST" in verdict.unprobed
    assert surface_pg.scope_sql("loom") in ch.executed() and app.closed() == ""
    assert not [s for s in ch.executed() if s.startswith("CREATE USER")]

    # A missing profile the setting does not name fails the setup closed.
    ch = _fresh()
    ch.denied = ("CREATE SETTINGS PROFILE",)
    ch.refusal = server_error(
        "There is no settings profile `other` in `user directories`", code=180
    )
    assert "There is no settings profile `other`" in (await app.point(ch, rotate=True)).closed
    assert ch.executed()[-2:] == surface_pg.closed_sql("loom")


async def test_a_probe_that_reads_a_row_closes_the_views(postgres: dict[str, Any]) -> None:
    postgres["read"] = "sql_v1_memories answered rows to a user with no scope row"
    ch = _fresh()
    reason = (await app.point(ch, rotate=True)).closed
    assert reason.endswith("sql_v1_memories answered rows to a user with no scope row")
    assert ch.executed()[-2:] == surface_pg.closed_sql("loom")


# -- the domain ----------------------------------------------------------------------------


def test_two_deployments_on_one_cluster_name_two_roles_and_probe_users() -> None:
    other = "fedcba9876543210-0000"
    assert surface_pg.role_name(DEPLOYMENT) == ROLE
    assert surface_pg.role_name(other) == "loom_sql_surface_fedcba9876543210"
    assert surface_pg.probe_user(DEPLOYMENT) != surface_pg.probe_user(other)
    assert surface_pg.collection("loom") != surface_pg.collection("loom_b")
    with pytest.raises(ValueError):
        surface_pg.role_name("")


def test_the_verifier_answers_the_rfc_7677_exchange() -> None:
    """RFC 7677's SCRAM-SHA-256 example: a server holding the verifier accepts the client's
    proof and signs back as the RFC shows."""
    salt = base64.b64decode("W22ZaJ0SNY7soEsUEjb6gQ==")
    verifier = surface_pg.scram_verifier("pencil", salt)
    head, keys = verifier.split("$", 1)[1].split("$")
    assert head == f"4096:{base64.b64encode(salt).decode()}"
    stored, server = (base64.b64decode(k) for k in keys.split(":"))
    nonce = "rOprNGfwEbeRWgbNEkqO%hvYDpWUa2RaTCAfuxFIlj)hNlF$k0"
    auth = (
        f"n=user,r=rOprNGfwEbeRWgbNEkqO,r={nonce},s=W22ZaJ0SNY7soEsUEjb6gQ==,i=4096,"
        f"c=biws,r={nonce}"
    )
    proof = base64.b64decode("dHzbZapWIk4jUhN+Ute9ytag9zjfMHgsqmmiz7AndVQ=")
    signature = hmac.new(stored, auth.encode(), "sha256").digest()
    client_key = bytes(a ^ b for a, b in zip(proof, signature, strict=True))
    assert hashlib.sha256(client_key).digest() == stored
    expected = base64.b64decode("6rriTRBi23WpRR/wtup+mMhUZUn/dB5nLTJRsjl95G4=")
    assert hmac.new(server, auth.encode(), "sha256").digest() == expected


def test_the_role_is_bounded_by_the_transaction_setting_its_postgres_has() -> None:
    assert f"ALTER ROLE {ROLE} SET transaction_timeout = '60s'" in surface_pg.role_spec_sql(
        ROLE, 8, 170004
    )
    assert f"ALTER ROLE {ROLE} SET idle_in_transaction_session_timeout = '60s'" in (
        surface_pg.role_spec_sql(ROLE, 8, 160009)
    )


def test_the_setup_revokes_all_on_schema_loom_before_its_usage() -> None:
    """CREATE and a grant option the owner gave go with the USAGE, which is granted
    again in the same transaction. Each revoke cascades: a grant the role made through an
    option the owner gave it would otherwise make Postgres refuse the revoke."""
    access = surface_pg.role_access_sql(ROLE, 170000)
    revoke = access.index(f"REVOKE ALL ON SCHEMA loom FROM {ROLE} CASCADE")
    assert revoke < access.index(f"GRANT USAGE ON SCHEMA loom TO {ROLE}")
    revokes = [sql for sql in access if sql.startswith("REVOKE")]
    assert len(revokes) == 3
    assert all(sql.endswith(" CASCADE") for sql in revokes)


def _state(**changes: Any) -> surface_pg.RoleState:
    base = {
        "limit": 32,
        "config": ("statement_timeout=30s", "transaction_timeout=1min"),
        "privileges": tuple(GOOD_ROLE["privileges"]),
    }
    return surface_pg.RoleState(True, **{**base, **changes})


@pytest.mark.parametrize(
    "state, problem",
    [
        (surface_pg.RoleState(False), "it does not exist"),
        (_state(), ""),
        (_state(limit=-1), "its connection limit is -1"),
        (_state(config=("statement_timeout=30s",)), "it sets transaction_timeout to nothing"),
        (_state(config=("statement_timeout=0", "transaction_timeout=60s")), "statement_timeout"),
        (_state(config=("statement_timeout=2min", "transaction_timeout=60s")), "statement_timeout"),
        (_state(privileges=("loom USAGE", *_VIEWS)), "it lacks loom.sql_surface_scope SELECT"),
        (
            _state(privileges=(*_VIEWS, "loom.sql_surface_scope SELECT")),
            "it lacks loom USAGE",
        ),
        (
            _state(privileges=(*GOOD_ROLE["privileges"], "loom.sql_surface_scope INSERT")),
            "it holds loom.sql_surface_scope INSERT",
        ),
        # A column's privilege and a schema's are refused as a relation's is.
        (
            _state(privileges=(*GOOD_ROLE["privileges"], "loom.sql_access.org SELECT")),
            f"it holds loom.sql_access.org SELECT, {_BEYOND}",
        ),
        (_state(privileges=(*GOOD_ROLE["privileges"], "loom CREATE")), "it holds loom CREATE"),
        (_state(privileges=(*GOOD_ROLE["privileges"], "public USAGE")), "it holds public USAGE"),
        # A grant option is a privilege of its own, beyond the one the role holds.
        (
            _state(
                privileges=(
                    "loom USAGE WITH GRANT OPTION",
                    *_VIEWS,
                    "loom.sql_surface_scope SELECT",
                )
            ),
            f"it holds loom USAGE WITH GRANT OPTION, {_BEYOND}",
        ),
        # What it owns, and its privileges beyond relations and schemas, in any database.
        (
            _state(privileges=(*GOOD_ROLE["privileges"], "ownership of schema x")),
            f"it holds ownership of schema x, {_BEYOND}",
        ),
        # A database's privileges are named, so the admin revokes them and keeps CONNECT.
        (
            _state(privileges=(*GOOD_ROLE["privileges"], "TEMPORARY on database loomdb")),
            f"it holds TEMPORARY on database loomdb, {_BEYOND}",
        ),
        (
            _state(
                privileges=(
                    *GOOD_ROLE["privileges"],
                    "CONNECT WITH GRANT OPTION on database loomdb",
                )
            ),
            f"it holds CONNECT WITH GRANT OPTION on database loomdb, {_BEYOND}",
        ),
        (_state(member_of=("pg_read_all_data",)), "it is a member of pg_read_all_data"),
        (_state(attributes=("CREATEROLE",)), "it holds CREATEROLE"),
        # A grant the tables' owner did not make names its grantor, who revokes it.
        (
            _state(
                privileges=(*GOOD_ROLE["privileges"], "loom.sql_access SELECT"),
                granted_by_others=(("loom.sql_access SELECT", "g"),),
            ),
            f"it holds loom.sql_access SELECT (granted by g, who revokes it), {_BEYOND}",
        ),
        (
            _state(
                privileges=(*GOOD_ROLE["privileges"], "TEMPORARY on database loomdb"),
                granted_by_others=(("TEMPORARY on database loomdb", "dbadm"),),
            ),
            f"it holds TEMPORARY on database loomdb (granted by dbadm, who revokes it), {_BEYOND}",
        ),
        # A column grant the role made is named before the option `loom migrate` resets.
        (_state(privileges=(*GOOD_ROLE["privileges"], _SCOPE_OPTION), made=(_MADE,)), _GRANTED),
        # A column option another role gave it comes first: the owner's step leaves a grant
        # the role made through it, which that role's revoke with CASCADE takes.
        (
            _state(
                privileges=(*GOOD_ROLE["privileges"], _COLUMN_OPTION),
                granted_by_others=((_COLUMN_OPTION, "dbadm"),),
                made=(_MADE,),
            ),
            _BY_DBADM,
        ),
        # Two grants, left after a revoke of the option: one list, one step.
        (
            _state(made=(_MADE, "loom.sql_surface_scope.org SELECT to g")),
            f"it granted {_MADE}, loom.sql_surface_scope.org SELECT to g; {_OWNERS_STEP}",
        ),
        # A column grant the role made to itself, as the store reads it: the store leaves
        # the role's own grants out of granted_by_others, so the owner's step, which takes
        # this one, is named.
        (
            _state(
                privileges=(*GOOD_ROLE["privileges"], "loom.sql_surface_scope.user_name SELECT"),
                made=(f"loom.sql_surface_scope.user_name SELECT to {ROLE}",),
            ),
            f"it granted loom.sql_surface_scope.user_name SELECT to {ROLE}; {_OWNERS_STEP}",
        ),
        # What `loom migrate` cannot reset comes before what it can.
        (_state(limit=40, member_of=("pg_read_all_data",)), "it is a member of pg_read_all_data"),
    ],
)
def test_the_role_holds_its_limit_bounds_and_three_selects_alone(
    state: surface_pg.RoleState, problem: str
) -> None:
    found = surface_pg.role_problem(state, 32, 170000)
    assert (problem in found) if problem else found == ""


_WIDE = (*GOOD_ROLE["privileges"], "loom.sql_access SELECT")


@pytest.mark.parametrize(
    ("state", "left"),
    [
        (_state(), False),
        (_state(limit=40, privileges=_WIDE), False),
        (_state(member_of=("pg_read_all_data",)), True),
        (_state(attributes=("CREATEDB",)), True),
        (_state(privileges=(*GOOD_ROLE["privileges"], "public.other SELECT")), True),
        # The owner's revoke leaves a grant another role made.
        (_state(privileges=_WIDE, granted_by_others=(("loom.sql_access SELECT", "g"),)), True),
        # Another role's SELECT on one of the three views is what the role holds anyway.
        (_state(limit=40, granted_by_others=(("loom.sql_surface_scope SELECT", "g"),)), False),
        (_state(granted_by_others=(("loom USAGE", "g"),)), False),
        # The owner's revoke on a table takes its column grants too, and the setup revokes
        # CREATE on schema loom; another role's grant of either stays.
        (_state(privileges=(*GOOD_ROLE["privileges"], "loom.sql_access.org SELECT")), False),
        (_state(privileges=(*GOOD_ROLE["privileges"], "loom CREATE")), False),
        (
            _state(
                privileges=(*GOOD_ROLE["privileges"], "loom.sql_access.org SELECT"),
                granted_by_others=(("loom.sql_access.org SELECT", "g"),),
            ),
            True,
        ),
        (
            _state(
                privileges=(*GOOD_ROLE["privileges"], "loom CREATE"),
                granted_by_others=(("loom CREATE", "g"),),
            ),
            True,
        ),
        # A privilege on a column or a schema outside schema loom.
        (_state(privileges=(*GOOD_ROLE["privileges"], "public.other.a SELECT")), True),
        (_state(privileges=(*GOOD_ROLE["privileges"], "public CREATE")), True),
        # The setup's revokes take the grant options the owner gave in schema loom, but no
        # other role's.
        (_state(privileges=("loom USAGE WITH GRANT OPTION", *_VIEWS)), False),
        (
            _state(
                privileges=(*GOOD_ROLE["privileges"], _SCOPE_OPTION),
                granted_by_others=((_SCOPE_OPTION, "g"),),
            ),
            True,
        ),
        # Nothing the role owns, nor a privilege beyond relations and schemas, is reset.
        (_state(privileges=(*GOOD_ROLE["privileges"], "ownership of table loom.t")), True),
        (_state(privileges=(*GOOD_ROLE["privileges"], "privileges on function f(integer)")), True),
        (_state(privileges=(*GOOD_ROLE["privileges"], "TEMPORARY on database loomdb")), True),
        # The setup's revoke of the owner's option on a table leaves a column grant the role
        # made through it, so any grant the role made on a column is left to an admin.
        (_state(privileges=(*GOOD_ROLE["privileges"], _SCOPE_OPTION)), False),
        (_state(privileges=(*GOOD_ROLE["privileges"], _SCOPE_OPTION), made=(_MADE,)), True),
        (_state(made=(_MADE,)), True),
    ],
)
def test_what_migrate_leaves_in_a_role_loom_owns(state: surface_pg.RoleState, left: bool) -> None:
    assert surface_pg.holds_beyond_setup(state) is left


@pytest.mark.parametrize(
    ("superuser", "createrole", "state", "why", "grant"),
    [
        # A superuser holds CREATEROLE's powers without the attribute.
        (True, False, surface_pg.RoleState(False), "", ""),
        (True, False, _state(), "", ""),
        (False, True, surface_pg.RoleState(False), "", ""),
        (False, True, _state(admin_option=True), "", ""),
        # Postgres 16 and newer: CREATEROLE alters another role only with the ADMIN option,
        # which the grant gives.
        (False, True, _state(), _NO_ADMIN, _GRANT),
        (False, False, surface_pg.RoleState(False), _CANNOT_CREATE, ""),
        (False, False, _state(admin_option=True), _CANNOT_CREATE, ""),
    ],
)
def test_loom_sets_the_role_up_as_postgres_lets_it(
    superuser: bool, createrole: bool, state: surface_pg.RoleState, why: str, grant: str
) -> None:
    found = surface_pg.setup_problem(
        ROLE, state, member="loom", superuser=superuser, createrole=createrole
    )
    assert found == (why, grant)


@pytest.mark.parametrize(
    "dsn, parts",
    [
        (
            "postgresql://u:p%40ss@db1.internal:6432,db2:5432/loom?sslmode=verify-full"
            "&sslrootcert=/etc/ca.pem",
            ("db1.internal", "6432", "loom", "verify-full", "/etc/ca.pem"),
        ),
        ("postgres://u@[::1]/loom", ("::1", "5432", "loom", "", "")),
        (
            "host=db1,db2 port=6432,5432 dbname='lo om' sslmode=require user=u",
            ("db1", "6432", "lo om", "require", ""),
        ),
    ],
)
def test_the_link_is_the_dsns_first_host(dsn: str, parts: tuple[str, ...]) -> None:
    found = surface_pg.dsn_parts(dsn)
    keys = ("host", "port", "dbname", "sslmode", "sslrootcert")
    assert tuple(found.get(k, "") for k in keys) == parts


def test_a_verifying_link_needs_a_ca_clickhouse_can_be_given() -> None:
    link = surface_pg.Link("db", 5432, "loom", "verify-full", "")
    assert "LOOM_SQL_SURFACE_PG_CA_PEM" in surface_pg.link_problem(link)
    assert surface_pg.link_problem(surface_pg.Link("db", 5432, "loom", "verify-full", "PEM")) == ""
    assert "no host" in surface_pg.link_problem(surface_pg.Link("", 5432, "loom", "", ""))


def test_the_collection_quotes_every_value_and_an_alter_sets_them_all_again() -> None:
    """A DSN moved to another database moves the collection at the next `loom migrate`."""
    link = surface_pg.Link("db", 5432, "lo'om", "verify-full", "-----BEGIN-----\nx\n")
    keys = surface_pg.collection_keys(link, ROLE, "pa'ss", 3)
    create = surface_pg.create_collection_sql(NAME, keys)
    assert "password = 'pa\\'ss'" in create and "database = 'lo\\'om'" in create
    assert "sslmode = 'verify-full'" in create and "sslrootcert_pem = '-----BEGIN-----" in create
    assert "postgresql_connection_pool_auto_close_connection = 1" in create
    alter = surface_pg.alter_collection_sql(NAME, keys)
    assert alter == f"ALTER NAMED COLLECTION `{NAME}` SET {', '.join(keys)}"
    assert "database = 'lo\\'om'" in alter and f"user = '{ROLE}'" in alter


@pytest.mark.parametrize(
    "limit, replicas, size", [(32, 1, 10), (32, 3, 3), (32, 4, 2), (3, 1, 1), (32, 10, 1)]
)
def test_every_replicas_three_pools_fit_under_the_roles_limit(
    limit: int, replicas: int, size: int
) -> None:
    """The link table's pool counts beside the scope and restricted ones."""
    assert surface_pg.pool_size(limit, replicas) == size
    assert len(surface_pg.TABLES) * replicas * size <= limit
    assert surface_pg.split_problem(limit, replicas) == ""


@pytest.mark.parametrize("limit, replicas, pools", [(32, 20, 60), (32, 11, 33), (2, 1, 3)])
def test_a_limit_under_one_connection_per_pool_is_refused(
    limit: int, replicas: int, pools: int
) -> None:
    assert surface_pg.pool_size(limit, replicas) == 0
    problem = surface_pg.split_problem(limit, replicas)
    assert problem.startswith(f"LOOM_SQL_SURFACE_PG_CONNECTIONS {limit} cannot give")
    assert f"raise it to at least {pools} and run `loom migrate`" in problem


def test_the_tables_record_the_replica_count_and_the_limit_their_pools_were_split_for() -> None:
    split = surface_pg.Split(replicas=6, limit=64)
    made = surface_pg.table_sql("loom", surface_pg.SCOPE_TABLE, NAME, replace=True, split=split)
    assert made.endswith(
        "ENGINE = PostgreSQL(`loom_sql_surface`, table = 'sql_surface_scope', schema = 'loom') "
        "COMMENT 'pools split for replicas: 6 under limit: 64'"
    )
    assert surface_pg.split_for(surface_pg.split_comment(split)) == split
    for unrecorded in ("", "hand made", "pools split for replicas: 6"):
        assert surface_pg.split_for(unrecorded) == (0, 0)
    tables = {t: surface_pg.engine_full(NAME, t) for t in surface_pg.TABLES}
    comments = dict.fromkeys(surface_pg.TABLES, surface_pg.split_comment(split))
    assert surface_pg.Surface("", "", tables, comments).split() == split
    # None while one table records another split, or none.
    differing = (surface_pg.Split(2, 64), surface_pg.Split(6, 32))
    for other in ["", *map(surface_pg.split_comment, differing)]:
        mixed = {**comments, surface_pg.LINK_TABLE: other}
        assert surface_pg.Surface("", "", tables, mixed).split() == (0, 0)
    assert surface_pg.Surface("", "", tables, {}).split() == (0, 0)


@pytest.mark.parametrize(
    "setting, split, replicas, overrun",
    [
        (32, (2, 32), 2, False),
        (32, (6, 32), 6, False),
        (32, (6, 32), 2, False),
        (32, (4, 32), 5, False),  # pools of 2: 30 sessions
        (32, (2, 32), 3, True),
        (32, (2, 32), 6, True),
        (64, (4, 64), 4, False),
        (64, (4, 64), 5, True),  # pools of 5: 75 sessions
    ],
)
def test_more_replicas_than_the_split_was_made_for_can_overrun_the_limit(
    setting: int, split: tuple[int, int], replicas: int, overrun: bool
) -> None:
    problem = surface_pg.overrun_problem(setting, surface_pg.Split(*split), replicas)
    assert bool(problem) is overrun
    assert not problem or f"and the {replicas} that read them could open " in problem
    assert not problem or problem.endswith("run `loom migrate`")


@pytest.mark.parametrize(
    "setting, split, replicas",
    [(32, (4, 64), 4), (32, (4, 64), 5), (64, (4, 32), 5), (8, (4, 32), 2)],
)
def test_a_setting_that_differs_from_the_recorded_limit_asks_for_migrate(
    setting: int, split: tuple[int, int], replicas: int
) -> None:
    """The setting was lowered or raised since the split: the role and the pools keep the
    recorded limit until `loom migrate` applies the new one, whatever the replica count."""
    problem = surface_pg.overrun_problem(setting, surface_pg.Split(*split), replicas)
    assert problem.endswith(
        f"split under a limit of {split[1]}, not LOOM_SQL_SURFACE_PG_CONNECTIONS {setting}: "
        "run `loom migrate`"
    )


@pytest.mark.parametrize(
    "setting, split, replicas", [(32, (4, 32), 11), (8, (4, 32), 100), (8, (0, 0), 3)]
)
def test_a_limit_the_replicas_cannot_be_split_over_comes_before_the_overrun(
    setting: int, split: tuple[int, int], replicas: int
) -> None:
    """A `loom migrate` would refuse these replicas at this setting, so the limit to set is
    what to fix, whatever the tables record."""
    problem = surface_pg.overrun_problem(setting, surface_pg.Split(*split), replicas)
    assert problem == surface_pg.split_problem(setting, replicas) != ""


@pytest.mark.parametrize(
    "engine, own",
    [
        ("PostgreSQL(loom_sql_surface, `table` = 'sql_surface_scope', schema = 'loom')", True),
        (r"PostgreSQL(`loom_sql_surface`, table = \'sql_surface_scope\', schema = \'loom\')", True),
        ("PostgreSQL(other_sql_surface, `table` = 'sql_surface_scope', schema = 'loom')", False),
        ("PostgreSQL(loom_sql_surface, `table` = 'sql_access', schema = 'loom')", False),
        ("MergeTree", False),
    ],
)
def test_a_table_is_the_deployments_own_only_over_its_collection_and_view(
    engine: str, own: bool
) -> None:
    assert surface_pg.own_table(NAME, surface_pg.SCOPE_TABLE, engine) is own


def test_the_surface_reads_postgres_only_when_both_views_and_all_three_tables_do() -> None:
    def surface(rows: list[dict[str, Any]]) -> surface_pg.Surface:
        found = {r["name"]: r for r in rows}
        tables = {t: found[t]["engine_full"] for t in surface_pg.TABLES if t in found}
        return surface_pg.Surface(
            found[surface_pg.SCOPE]["as_select"],
            found[surface_pg.RESTRICTED]["as_select"],
            tables,
            {},
        )

    assert surface(_pointed()).pointed(NAME)
    assert not surface(_pointed()).pointed("loom_b_sql_surface")
    clickhouse = surface(_views(ON_CLICKHOUSE))
    assert clickhouse.made and clickhouse.on_clickhouse() and not clickhouse.closed()
    closed = surface(_views({**ON_CLICKHOUSE, surface_pg.SCOPE: surface_pg.CLOSED_SCOPE}))
    assert closed.closed() and not closed.on_clickhouse() and not closed.pointed(NAME)
    assert not surface_pg.Surface("", "", {}, {}).made


# -- loom doctor ---------------------------------------------------------------------------


def _link(**changes: Any) -> dict[str, Any]:
    row = {
        "host": "ch1",
        "ssl": "true",
        "version": "TLSv1.3",
        "client_addr": "10.1.2.3",
        "statement_timeout": "30s",
        "transaction_timeout": "1min",
        "idle_timeout": "0",
    }
    return {**row, **changes}


@pytest.mark.parametrize(
    "rows, sslmode, grade, says",
    [
        ([_link()], "verify-full", "PASS", "1 replica(s): TLS, bounded"),
        ([_link(ssl="false")], "verify-full", "FAIL", "ch1: not TLS"),
        ([_link(statement_timeout="0")], "verify-full", "FAIL", "statement_timeout is 0"),
        (
            [_link(transaction_timeout="", idle_timeout="1min")],
            "verify-full",
            "PASS",
            "1 replica(s)",
        ),
        ([_link(client_addr="8.8.4.4/32")], "verify-full", "WARN", "from 8.8.4.4"),
        ([_link()], "require", "FAIL", "sslmode is require, not verify-full"),
        ([_link(ssl="false")], "", "FAIL", "sslmode is unset, not verify-full; ch1: not TLS"),
    ],
)
def test_the_link_check_wants_tls_the_roles_bounds_and_a_private_address(
    rows: list[dict[str, Any]], sslmode: str, grade: str, says: str
) -> None:
    name, found, text = app.link_check(rows, sslmode)
    assert name == "sql_surface_link" and found == grade and says in text


async def test_the_doctor_reports_a_closed_scope_as_the_problem(postgres: dict[str, Any]) -> None:
    closed = {**ON_CLICKHOUSE, surface_pg.SCOPE: surface_pg.CLOSED_SCOPE}
    ch = _CH().on("FROM system.tables", _views(closed))
    [(name, grade, text)] = await app.doctor_checks(ch)
    assert (name, grade) == ("sql_surface", "FAIL")
    assert "sql_surface_unprovisioned" in text and "admits no row" in text


def _doctored(
    *,
    granted: int = 1,
    sources: Any = None,
    split: tuple[int, int] = (1, 32),
    replicas: int = 1,
) -> _CH:
    """A ClickHouse whose views read Postgres, as `loom doctor` finds it, with `replicas`
    replicas and the tables' pools made for `split` (replicas, limit); `sources` answers
    the reads of the two source views."""
    ch = _CH().on("FROM system.tables", _pointed(split))
    ch.on("CHECK GRANT", [{"": granted}])
    ch.on("FROM system.databases", [{"engine": "Replicated" if replicas > 1 else "Atomic"}])
    storage = "keeper" if replicas > 1 else "local"
    hosts = [{"host": f"ch{i + 1}", "storage": storage} for i in range(replicas)]
    ch.on("named_collections_storage.type", hosts)
    ch.on("AS host, count() AS n FROM ", sources or [{"view": "v", "host": "ch1", "n": 0}])
    ch.on("FROM loom.sql_surface_link_pg", [_link()])
    ch.on("FROM system.users", [{"n": 0}])
    return ch


@pytest.fixture
def doctor(postgres: dict[str, Any]) -> dict[str, Any]:
    """The Postgres mode with the surface's role as `loom migrate` set it."""
    postgres["conn"] = _Conn(roles=[GOOD_ROLE])
    return postgres


_ADMIN_FIX = (
    "an admin fixes it before the next `loom migrate`, which refuses the role as it is and "
    "closes the surface"
)


@pytest.mark.parametrize(
    ("password", "fix"), [("", "run `loom migrate`"), ("the admin's", _ADMIN_FIX)]
)
async def test_the_doctor_reads_the_role_as_postgres_holds_it(
    doctor: dict[str, Any], monkeypatch: pytest.MonkeyPatch, password: str, fix: str
) -> None:
    """A connection limit changed in Postgres after `loom migrate` fails the doctor, and so
    does a grant in schema loom beyond the three views. `loom migrate` resets both in a role
    Loom owns, but refuses an admin's role (LOOM_SQL_SURFACE_PG_PASSWORD) that differs and
    closes the surface, so an admin fixes that one first. The doctor only reads the role."""
    monkeypatch.setattr(settings, "sql_surface_pg_password", password)
    doctor["conn"] = _Conn(roles=[{**GOOD_ROLE, "conn_limit": 40}])
    name, grade, text = (await app.doctor_checks(_doctored()))[0]
    assert (name, grade) == ("sql_surface", "FAIL")
    assert text == (
        f"the Postgres role {ROLE}: its connection limit is 40, not "
        f"LOOM_SQL_SURFACE_PG_CONNECTIONS 32: {fix}"
    )
    assert doctor["conn"].sent == []
    # A role holding more than its USAGE on schema loom and SELECT on the three views.
    wide = ["loom CREATE", "loom USAGE WITH GRANT OPTION", *_VIEWS, "loom.sql_access SELECT"]
    doctor["conn"] = _Conn(roles=[{**GOOD_ROLE, "privileges": wide}])
    text = (await app.doctor_checks(_doctored()))[0][2]
    assert text == (
        f"the Postgres role {ROLE}: it holds loom CREATE, loom USAGE WITH GRANT OPTION, "
        f"loom.sql_access SELECT, {_BEYOND}: {fix}"
    )
    assert doctor["conn"].sent == []


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"member_of": ["pg_read_all_data"]}, "it is a member of pg_read_all_data"),
        ({"attributes": ["CREATEDB"]}, "it holds CREATEDB"),
        (
            {"privileges": [*GOOD_ROLE["privileges"], "public.other SELECT"]},
            f"it holds public.other SELECT, {_BEYOND}",
        ),
        (
            {"privileges": [*GOOD_ROLE["privileges"], "public CREATE"]},
            f"it holds public CREATE, {_BEYOND}",
        ),
        # A column grant another role made, which the owner's revoke on the table leaves.
        (
            {
                "privileges": [*GOOD_ROLE["privileges"], "loom.sql_access.org SELECT"],
                "granted_by_others": [["loom.sql_access.org SELECT", "loom_grantor"]],
            },
            "it holds loom.sql_access.org SELECT (granted by loom_grantor, who revokes it), "
            f"{_BEYOND}",
        ),
        # A grant in schema loom another role made, which `loom migrate`'s revoke leaves.
        (
            {
                "privileges": [*GOOD_ROLE["privileges"], "loom.sql_access SELECT"],
                "granted_by_others": [["loom.sql_access SELECT", "loom_grantor"]],
            },
            f"it holds loom.sql_access SELECT (granted by loom_grantor, who revokes it), {_BEYOND}",
        ),
        (
            {
                "privileges": [*GOOD_ROLE["privileges"], _SCOPE_OPTION],
                "granted_by_others": [[_SCOPE_OPTION, "loom_grantor"]],
            },
            f"it holds {_SCOPE_OPTION} (granted by loom_grantor, who revokes it), {_BEYOND}",
        ),
        ({"privileges": [*GOOD_ROLE["privileges"], _SCOPE_OPTION], "made": [_MADE]}, _GRANTED),
        (
            {"privileges": [*GOOD_ROLE["privileges"], "ownership of schema x"]},
            f"it holds ownership of schema x, {_BEYOND}",
        ),
        # The limit `loom migrate` resets is not what the doctor names here.
        (
            {"conn_limit": 40, "member_of": ["pg_read_all_data"]},
            "it is a member of pg_read_all_data",
        ),
    ],
)
async def test_the_doctor_sends_an_admin_to_what_migrate_leaves_in_a_role_loom_owns(
    doctor: dict[str, Any], change: dict[str, Any], problem: str
) -> None:
    """`loom migrate` resets a role Loom owns only in its limit, bounds and grants in schema
    loom, then refuses anything else and closes the surface."""
    doctor["conn"] = _Conn(roles=[{**GOOD_ROLE, **change}])
    text = (await app.doctor_checks(_doctored()))[0][2]
    assert text == f"the Postgres role {ROLE}: {problem}: {_ADMIN_FIX}"
    assert doctor["conn"].sent == []


@pytest.mark.parametrize(
    ("createrole", "why", "lead"),
    [(False, _CANNOT_CREATE, ""), (True, _NO_ADMIN, _LEAD)],
)
@pytest.mark.parametrize(
    ("change", "found"),
    [
        ({}, ""),
        (
            {"conn_limit": 40},
            f"the Postgres role {ROLE}: its connection limit is 40, not "
            "LOOM_SQL_SURFACE_PG_CONNECTIONS 32; ",
        ),
        # The admin's steps leave a membership in place, as `loom migrate` would.
        (
            {"member_of": ["pg_read_all_data"]},
            f"the Postgres role {ROLE}: it is a member of pg_read_all_data: an admin fixes it; ",
        ),
    ],
)
async def test_when_loom_may_not_set_the_role_up_the_doctor_names_the_admins_steps(
    doctor: dict[str, Any],
    createrole: bool,
    why: str,
    lead: str,
    change: dict[str, Any],
    found: str,
) -> None:
    """Loom's Postgres role cannot create roles, or lacks the ADMIN option on the role that
    exists: the next `loom migrate` refuses a role Loom owns before it reads it and closes
    the surface, so the doctor fails a sound role too and gives the admin's steps in place
    of `loom migrate`, led by the grant of the ADMIN option when that is all it lacks."""
    role = {**GOOD_ROLE, "admin_option": False, **change}
    doctor["conn"] = _Conn(createrole=createrole, roles=[role])
    name, grade, text = (await app.doctor_checks(_doctored()))[0]
    steps = "; ".join(surface_pg.admin_role_sql(ROLE, 32, 170000, exists=True))
    assert (name, grade) == ("sql_surface", "FAIL")
    assert text == (
        f"{found}LOOM_SQL_SURFACE_PG_PASSWORD is unset and {why}, so the next `loom migrate` "
        f"refuses and closes the surface: {lead}an admin runs {steps}; then set "
        "LOOM_SQL_SURFACE_PG_PASSWORD to that password and run `loom migrate`"
    )
    assert doctor["conn"].sent == []


async def test_the_doctor_passes_a_superuser_without_createrole(doctor: dict[str, Any]) -> None:
    doctor["conn"] = _Conn(superuser=True, createrole=False, roles=[GOOD_ROLE])
    assert (await app.doctor_checks(_doctored()))[0] == ("sql_surface", "PASS", "reads Postgres")


async def test_an_admins_role_needs_no_createrole(
    doctor: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "sql_surface_pg_password", "the admin's")
    doctor["conn"] = _Conn(createrole=False, roles=[GOOD_ROLE])
    assert (await app.doctor_checks(_doctored()))[0] == ("sql_surface", "PASS", "reads Postgres")


async def test_the_doctor_names_a_missing_grant_and_a_source_that_fails(
    doctor: dict[str, Any],
) -> None:
    def unreachable(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise server_error("Connection to Postgres refused", code=614)

    [(name, grade, text), _link_check] = await app.doctor_checks(
        _doctored(granted=0, sources=unreachable)
    )
    assert (name, grade) == ("sql_surface", "FAIL")
    assert "lacks CREATE NAMED COLLECTION, ALTER NAMED COLLECTION, NAMED COLLECTION ON" in text
    assert "TABLE ENGINE ON PostgreSQL" in text and "SELECT ON system.server_settings" in text
    assert "a source view failed: " in text and "Connection to Postgres refused" in text

    assert (await app.doctor_checks(_doctored()))[0] == ("sql_surface", "PASS", "reads Postgres")


async def test_the_doctor_fails_when_more_replicas_read_the_tables_than_their_split_counts(
    doctor: dict[str, Any],
) -> None:
    """Pools split for 2 replicas hold 5 connections each: 6 replicas could open 90 sessions
    under a limit of 32. A `loom migrate` that splits for 6 clears it."""
    checks = await app.doctor_checks(_doctored(split=(2, 32), replicas=6))
    [(name, grade, text), _link_check] = checks
    assert (name, grade) == ("sql_surface", "FAIL")
    assert text == (
        "the source tables' pools were split for 2 replica(s) under the role's limit of 32, "
        "and the 6 that read them could open 90 sessions, past it: run `loom migrate`"
    )
    checks = await app.doctor_checks(_doctored(split=(6, 32), replicas=6))
    assert checks[0] == ("sql_surface", "PASS", "reads Postgres")
    # Fewer replicas than the split was made for open fewer sessions.
    checks = await app.doctor_checks(_doctored(split=(6, 32), replicas=2))
    assert checks[0] == ("sql_surface", "PASS", "reads Postgres")


async def test_the_doctor_counts_the_analyst_computes_replicas_against_the_split(
    doctor: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Analyst replicas added since the split was made build pools of their own."""
    analyst = _CH()
    analyst.on("FROM system.databases", [{"engine": "Replicated"}])
    replicas = [{"host": f"an{i}", "storage": "keeper"} for i in range(2)]
    analyst.on("named_collections_storage.type", replicas)
    analyst.on("AS host, count() AS n FROM ", [{"view": "v", "host": "an0", "n": 0}])
    analyst.on("FROM loom.sql_surface_link_pg", [_link(host="an0")])
    _analyst_compute(monkeypatch, analyst)
    name, grade, text = (await app.doctor_checks(_doctored(split=(2, 32), replicas=2)))[0]
    assert (name, grade) == ("sql_surface", "FAIL")
    assert text == (
        "the source tables' pools were split for 2 replica(s) under the role's limit of 32, "
        "and the 4 that read them could open 60 sessions, past it: run `loom migrate`"
    )


async def test_the_doctor_checks_the_limit_the_split_was_made_under(
    doctor: dict[str, Any],
) -> None:
    """LOOM_SQL_SURFACE_PG_CONNECTIONS lowered to 32 since a split for 4 replicas under 64:
    the pools hold 5 connections each and the role keeps 64 until `loom migrate`, so the 4
    replicas could open 60 sessions where the connection budget counts 32."""
    doctor["conn"] = _Conn(roles=[{**GOOD_ROLE, "conn_limit": 64}])
    name, grade, text = (await app.doctor_checks(_doctored(split=(4, 64), replicas=4)))[0]
    assert (name, grade) == ("sql_surface", "FAIL")
    assert text == (
        "the source tables' pools were split under a limit of 64, not "
        "LOOM_SQL_SURFACE_PG_CONNECTIONS 32: run `loom migrate`; the Postgres role "
        f"{ROLE}: its connection limit is 64, not LOOM_SQL_SURFACE_PG_CONNECTIONS 32: run "
        "`loom migrate`"
    )


async def test_the_doctor_names_the_limit_to_set_when_a_migrate_would_refuse_the_replicas(
    doctor: dict[str, Any],
) -> None:
    """Pools split for 4 replicas hold 2 connections each, so 11 replicas could open 66
    sessions under a limit of 32. A `loom migrate` would refuse 11 replicas at 32, so the
    doctor names the limit to set."""
    name, grade, text = (await app.doctor_checks(_doctored(split=(4, 32), replicas=11)))[0]
    assert (name, grade) == ("sql_surface", "FAIL")
    assert text == (
        "LOOM_SQL_SURFACE_PG_CONNECTIONS 32 cannot give a connection to each of the 33 pools "
        "of 11 ClickHouse replica(s), one per table: raise it to at least 33 and run "
        "`loom migrate`"
    )


async def test_the_doctor_fails_tables_that_record_no_split(doctor: dict[str, Any]) -> None:
    name, grade, text = (await app.doctor_checks(_doctored(split=(0, 0))))[0]
    assert (name, grade) == ("sql_surface", "FAIL")
    assert text == "the source tables record no split, or differing ones: run `loom migrate`"


async def test_the_doctor_warns_of_a_probe_that_did_not_run(doctor: dict[str, Any]) -> None:
    ch = _doctored()
    ch.denied = ("CREATE SETTINGS PROFILE",)
    name, grade, text = (await app.doctor_checks(ch))[0]
    assert (name, grade) == ("sql_surface", "WARN")
    assert text.startswith("reads Postgres; the probe did not run: this ClickHouse user lacks")


async def test_the_doctor_reads_the_analyst_compute_too(
    doctor: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreachable(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise server_error("Connection to `pg.internal:5433` failed", code=614)

    analyst = _CH()
    analyst.on("FROM system.databases", [{"engine": "Atomic"}])
    analyst.on("named_collections_storage.type", [{"host": "an0", "storage": "local"}])
    analyst.on("count() AS n FROM loom.sql_surface_", unreachable)
    analyst.on("FROM loom.sql_surface_link_pg", [_link(host="an0", ssl="false")])
    _analyst_compute(monkeypatch, analyst)
    checks = await app.doctor_checks(_doctored())
    assert checks[0][:2] == ("sql_surface", "FAIL")
    assert "a source view failed: " in checks[0][2] and "pg.internal:5433" in checks[0][2]
    assert checks[1][:2] == ("sql_surface_link", "FAIL") and "an0: not TLS" in checks[1][2]
    assert sorted(doctor["hosts"]) == ["", "analyst.internal"] and analyst.disconnected


async def test_the_doctor_checks_the_serving_compute_alone_past_an_analyst_it_cannot_reach(
    doctor: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An analyst compute that cannot be connected is a problem of its own, and the serving
    compute's checks, its link line and its probe still run."""
    _refused(monkeypatch)
    ch = _doctored(granted=0)
    [(name, grade, text), link] = await app.doctor_checks(ch)
    assert (name, grade) == ("sql_surface", "FAIL")
    assert "lacks CREATE NAMED COLLECTION" in text
    assert "Loom could not connect to LOOM_CH_ANALYST_HOST (analyst.internal): " in text
    assert "loom migrate" not in text  # the surface is open: the host is what to fix
    assert link == ("sql_surface_link", "FAIL", "LOOM_PG_DSN's sslmode is unset, not verify-full")
    assert ch.statements("count() AS n FROM loom.sql_surface_")
    assert doctor["hosts"] == [""]


async def test_the_doctor_checks_the_serving_compute_alone_past_analyst_replicas_it_cannot_read(
    doctor: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An analyst compute that connects but whose replicas cannot be read is left out of
    the source, link and probe checks."""

    def unread(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise server_error("All connection tries failed", code=279)

    analyst = _CH()
    analyst.on("FROM system.databases", [{"engine": "Atomic"}])
    analyst.on("named_collections_storage.type", unread)
    analyst.on("FROM loom.sql_surface_link_pg", [_link(host="an0", ssl="false")])
    _analyst_compute(monkeypatch, analyst)
    [(name, grade, text), link] = await app.doctor_checks(_doctored())
    assert (name, grade) == ("sql_surface", "FAIL")
    assert text.startswith("LOOM_CH_ANALYST_HOST's replicas were not read: ")
    assert "All connection tries failed" in text and "an0" not in link[2]
    assert not analyst.statements("count() AS n") and doctor["hosts"] == [""]
    assert analyst.disconnected


async def test_the_doctor_lists_a_replica_both_computes_reach_once(
    doctor: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """LOOM_CH_ANALYST_HOST may name a replica of the serving compute."""
    monkeypatch.setattr(settings, "pg_dsn", f"{settings.pg_dsn}?sslmode=verify-full")
    analyst = _CH()
    analyst.on("FROM system.databases", [{"engine": "Atomic"}])
    analyst.on("named_collections_storage.type", [{"host": "ch1", "storage": "local"}])
    analyst.on("count() AS n FROM loom.sql_surface_", [{"view": "v", "host": "ch1", "n": 0}])
    analyst.on("FROM loom.sql_surface_link_pg", [_link()])
    _analyst_compute(monkeypatch, analyst)
    checks = await app.doctor_checks(_doctored())
    assert checks == [
        ("sql_surface", "PASS", "reads Postgres"),
        ("sql_surface_link", "PASS", "1 replica(s): TLS, bounded"),
    ]


async def test_the_doctor_names_a_missing_operator_profile(
    doctor: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "ch_profile_analyst", "analyst_work")
    ch = _doctored()
    ch.denied = ("CREATE SETTINGS PROFILE",)
    ch.refusal = server_error("There is no settings profile `analyst_work`", code=180)
    name, grade, text = (await app.doctor_checks(ch))[0]
    assert (name, grade) == ("sql_surface", "WARN")
    assert text == f"reads Postgres; the probe did not run: {app.NO_OPERATOR_PROFILE}"


async def test_the_doctor_skips_the_role_and_the_probe_while_a_run_holds_the_lock(
    doctor: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    @asynccontextmanager
    async def held(*, wait: bool) -> AsyncIterator[Any]:
        assert wait is False
        yield None

    monkeypatch.setattr(store, "locked", held)
    ch = _doctored()
    checks = await app.doctor_checks(ch)
    assert checks[0] == (
        "sql_surface",
        "FAIL",
        "the role and the probe were not checked: a provisioning run holds the lock",
    )
    assert checks[1][:2] == ("sql_surface_link", "FAIL")  # the DSN names no sslmode
    assert not ch.statements("system.users")


class _Reader:
    """A client logged in as the probe user: the views' read answers `counts`, or fails."""

    def __init__(self, counts: list[tuple[str, int]], fails: Exception | None = None) -> None:
        self.counts, self.fails, self.sql, self.closed = counts, fails, "", False

    def query(self, sql: str) -> Any:
        self.sql = sql
        if self.fails:
            raise self.fails
        return type("Result", (), {"result_rows": self.counts})()

    def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize(
    "counts, fails, says",
    [
        ([(v, 0) for v in surface.VIEWS], None, ""),
        ([("sql_v1_memories", 0), ("sql_v1_runs", 2)], None, "sql_v1_runs answered rows"),
        ([], server_error("Not enough privileges", code=497), "could not read the views: "),
    ],
)
def test_the_probe_reads_every_view_in_one_statement(
    monkeypatch: pytest.MonkeyPatch, counts: list[tuple[str, int]], fails: Any, says: str
) -> None:
    from server.insights.store import sql_access as access_store

    reader = _Reader(counts, fails)
    monkeypatch.setattr(access_store, "log_in", lambda user, password, host: reader)
    monkeypatch.setattr(settings, "ch_database", "loom")
    found = app._read_views("probe", "pw")
    assert (says in found) if says else found == ""
    assert reader.closed and reader.sql.count(" UNION ALL ") == len(surface.VIEWS) - 1
    for view in surface.VIEWS:
        assert f"SELECT '{view}' AS view, count() AS n FROM loom.`{view}`" in reader.sql


def test_a_probe_that_cannot_log_in_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.insights.store import sql_access as access_store

    hosts: list[str] = []

    def refused(user: str, password: str, host: str) -> Any:
        hosts.append(host)
        raise server_error("Authentication failed", code=516)

    monkeypatch.setattr(access_store, "log_in", refused)
    assert app._read_views("probe", "pw").startswith("could not log in: ")
    found = app._read_views("probe", "pw", "analyst.internal")
    assert found.startswith("could not log in at LOOM_CH_ANALYST_HOST: ")
    assert hosts == ["", "analyst.internal"]


# -- where it runs -------------------------------------------------------------------------


def test_the_boot_points_the_views_before_the_one_time_copies() -> None:
    """The grants' copy refuses while the scope view reads ClickHouse, so every Postgres
    boot points it first, once the storage authority is checked."""
    from tests.unit.lifespan_calls import lifespan_calls

    wanted = [
        "boot.require_storage_authority",
        "boot.point_sql_surface",
        "boot.carry_clickhouse_only_rows",
    ]
    assert [c for c in lifespan_calls() if c in wanted] == wanted


def test_loom_migrate_points_the_views_before_the_copies(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from server import boot
    from server.cli import _ch
    from server.core import pg_profile
    from server.knowledge.app import saved_boot, source_states_boot, threads_boot

    ran: list[str] = []

    async def noop(*_a: Any, **_k: Any) -> int:
        return 0

    async def point(ch: Any, *, rotate: bool) -> app.Verdict:
        ran.append(f"point rotate={rotate}")
        return app.Verdict(closed="the role holds CREATEROLE")

    async def steps(ch: Any) -> list[str]:
        ran.append("one-time steps")
        return [boot.COPY_SQL_ACCESS]

    class _Client:
        async def connect(self) -> None:
            return None

    monkeypatch.setattr(core_ch, "get_client", _Client)
    monkeypatch.setattr(_ch, "disconnect", noop)
    monkeypatch.setattr(pg_profile, "check_recorded_deployment", noop)
    monkeypatch.setattr(source_states_boot, "copy_at_boot", noop)
    monkeypatch.setattr(threads_boot, "walk", AsyncMock(return_value=threads_boot.Copied()))
    monkeypatch.setattr(saved_boot, "walk", AsyncMock(return_value=saved_boot.Copied()))
    monkeypatch.setattr(app, "point", point)
    monkeypatch.setattr(boot, "carry_moved_queues", steps)
    # A surface that stays closed is reported, and `loom migrate` goes on.
    assert _ch.run_postgres_copies(one_time_steps=True) == 0
    assert ran == ["point rotate=True", "one-time steps"]
    assert "the SQL surface admits no row: the role holds CREATEROLE" in capsys.readouterr().err


@pytest.mark.parametrize(
    "verdict, out, err",
    [
        (OPEN, "✓ Postgres: the SQL surface reads its grants from Postgres", ""),
        (app.Verdict(unpointed=app.NOT_MADE), f"· Postgres: {app.NOT_MADE}", ""),
        (app.Verdict(unpointed=app.UNRECORDED), f"· Postgres: {app.UNRECORDED}", ""),
        (app.Verdict(unprobed="no access management"), "", "probe did not run: no access"),
        (app.Verdict(closed="no CA"), "", "✗ Postgres: the SQL surface admits no row: no CA"),
    ],
)
def test_loom_migrate_says_what_the_surface_reads(
    capsys: pytest.CaptureFixture[str], verdict: app.Verdict, out: str, err: str
) -> None:
    from server.cli import _ch

    _ch._print_sql_surface(verdict)
    printed = capsys.readouterr()
    assert (out in printed.out) if out else "✓" not in printed.out
    assert (err in printed.err) if err else printed.err == ""
