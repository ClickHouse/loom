"""A live Postgres target on LOOM_PG_DSN's server: a database of the run's own holding a
schema with one table of three rows, and login roles of it, each configured as a test
asks. By default a role passes every item of the Postgres checklist: it logs in, reads
the table alone, runs read-only transactions by default, and has a statement timeout and
a connection limit of its own. Each role also has a `work_mem` of its own.

The database and every role carry the run's suffix and are dropped by their exact names
afterwards. A test that uses it skips when LOOM_PG_DSN is not in the environment.

In this process, since the private host list is read at startup: the registration host is
the Postgres server's own, listed beside the test ClickHouse's for the test alone."""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import pytest
import pytest_asyncio

from server.live.domain.pgcheck import pg_ident as ident
from tests.integration._pg_database import create_database, drop_database

# What each role is created with: a statement timeout and a connection limit of its own,
# within what the checklist passes, and a session parameter's default that a call may
# change for its own session.
STATEMENT_TIMEOUT = "30s"
CONNECTION_LIMIT = 8
WORK_MEM = "4MB"


def _host(dsn: str) -> tuple[str, int]:
    """The DSN's host as the event-loop resolver reads it (no /etc/hosts), and its port."""
    parts = urlsplit(dsn)
    name = parts.hostname or "127.0.0.1"
    return ("127.0.0.1" if name == "localhost" else name), parts.port or 5432


@dataclass
class LivePg:
    admin_dsn: str
    database: str
    dsn: str
    suffix: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    roles: list[str] = field(default_factory=list)

    @property
    def schema(self) -> str:
        return f"live_pg_{self.suffix}"

    @property
    def table(self) -> str:
        """The registered table, as a live source's objects name it."""
        return f"{self.schema}.t"

    async def execute(self, *statements: str) -> None:
        """Run `statements` in the run's database as the server's administrator."""
        import asyncpg

        con = await asyncpg.connect(self.dsn)
        try:
            for statement in statements:
                await con.execute(statement)
        finally:
            await con.close()

    async def fetchval(self, sql: str) -> Any:
        import asyncpg

        con = await asyncpg.connect(self.dsn)
        try:
            return await con.fetchval(sql)
        finally:
            await con.close()

    async def prepare(self) -> None:
        schema = ident(self.schema)
        await self.execute(
            # Postgres 15 and later grant no CREATE on `public` to PUBLIC; older ones do.
            "REVOKE CREATE ON SCHEMA public FROM PUBLIC",
            f"CREATE SCHEMA {schema}",
            f"CREATE TABLE {schema}.t (id int PRIMARY KEY, note text)",
            f"INSERT INTO {schema}.t VALUES (1, 'first'), (2, 'second'), (3, 'third')",
        )

    async def role(
        self,
        label: str,
        *,
        connection_limit: int = CONNECTION_LIMIT,
        grants: Sequence[str] = (),
        table_select: bool = True,
    ) -> dict[str, Any]:
        """A login role of the run's database, as a live source body names it.
        `connection_limit`: -1 for none; `grants`: statements run after `GRANT SELECT` on
        the table (none without `table_select`), with `{role}` and `{table}`."""
        name, password = f"{label}_{self.suffix}", uuid.uuid4().hex
        role, table = ident(name), f"{ident(self.schema)}.t"
        self.roles.append(name)
        await self.execute(
            f"CREATE ROLE {role} LOGIN PASSWORD '{password}' CONNECTION LIMIT {connection_limit}",
            f"ALTER ROLE {role} SET default_transaction_read_only = on",
            f"ALTER ROLE {role} SET statement_timeout = '{STATEMENT_TIMEOUT}'",
            f"ALTER ROLE {role} SET work_mem = '{WORK_MEM}'",
            f"GRANT USAGE ON SCHEMA {ident(self.schema)} TO {role}",
            *([f"GRANT SELECT ON {table} TO {role}"] if table_select else []),
            *(g.format(role=role, table=table) for g in grants),
        )
        host, port = _host(self.admin_dsn)
        return {
            "engine": "postgres",
            "host": host,
            "port": port,
            "secure": False,
            "database": self.database,
            "login": name,
            "credential": password,
            "objects": [self.table],
        }

    async def drop(self) -> None:
        import asyncpg

        await drop_database(self.admin_dsn, self.database)
        admin = await asyncpg.connect(self.admin_dsn)
        try:
            for name in reversed(self.roles):
                await admin.execute(f"DROP ROLE IF EXISTS {ident(name)}")
        finally:
            await admin.close()
        self.roles.clear()


@pytest_asyncio.fixture
async def live_pg() -> AsyncIterator[LivePg]:
    if not os.environ.get("LOOM_PG_DSN"):
        pytest.skip("needs a Postgres server: LOOM_PG_DSN is not set")
    admin_dsn = os.environ["LOOM_PG_DSN"]
    database, dsn = await create_database(admin_dsn)
    target = LivePg(admin_dsn, database, dsn)
    try:
        await target.prepare()
        yield target
    finally:
        await _close_pools()
        await target.drop()


async def _close_pools() -> None:
    """Close the live sources' pools this process opened, before their database goes."""
    from server.live.app.engines import postgres

    pools, postgres._POOLS = postgres._POOLS, postgres._Pools()
    for held in pools._held.values():
        held.client.pool.terminate()


@pytest_asyncio.fixture
async def pg_served(live_pg: LivePg, served: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """`served`, with the Postgres server's host listed beside the test ClickHouse's."""
    from server.settings import settings
    from tests.integration._live_targets import host

    pg_host, _ = _host(live_pg.admin_dsn)
    monkeypatch.setattr(settings, "live_private_hosts", ",".join(sorted({host(), pg_host})))
    return served
