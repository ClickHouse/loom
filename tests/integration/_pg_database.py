"""A Postgres database of a test's own, migrated from empty and dropped afterwards, for
tests that write the cell state rows: in the shared database they would gate the
integration server (server/core/cell.py)."""

from __future__ import annotations

import contextlib
import os
import uuid
from collections.abc import AsyncIterator, Mapping
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import pytest

from server.core import pg
from server.core.schema import pg_migrate


def require_pg_dsn(authority: str, environ: Mapping[str, str]) -> None:
    """Refuse a run of the Postgres authority whose environment has no LOOM_PG_DSN.

    The fixtures read the DSN from the environment only, while the mode may come from
    the dotenv or settings file too: without this check every Postgres test of such a
    run skips and the run passes."""
    if authority == "postgres" and not environ.get("LOOM_PG_DSN"):
        raise pytest.UsageError(
            "the run is of the Postgres authority (LOOM_STORAGE_AUTHORITY=postgres from the "
            "environment, the dotenv file or the settings file) but LOOM_PG_DSN is not in "
            "the environment: export LOOM_PG_DSN"
        )


def with_database(dsn: str, name: str) -> str:
    return urlunsplit(urlsplit(dsn)._replace(path=f"/{name}"))


async def create_database(admin_dsn: str) -> tuple[str, str]:
    """A new, empty database on `admin_dsn`'s server: its name and its DSN."""
    import asyncpg

    name = f"loom_it_{uuid.uuid4().hex[:10]}"
    admin = await asyncpg.connect(admin_dsn)
    try:
        await admin.execute(f'CREATE DATABASE "{name}"')
    finally:
        await admin.close()
    return name, with_database(admin_dsn, name)


async def drop_database(admin_dsn: str, name: str, *, force: bool = True) -> None:
    """Drop `name`; without `force`, an open backend refuses the drop instead."""
    import asyncpg

    admin = await asyncpg.connect(admin_dsn)
    try:
        await admin.execute(
            f'DROP DATABASE IF EXISTS "{name}"' + (" WITH (FORCE)" if force else "")
        )
    finally:
        await admin.close()


async def _admin_execute(admin_dsn: str, *statements: str) -> None:
    import asyncpg

    admin = await asyncpg.connect(admin_dsn)
    try:
        for statement in statements:
            await admin.execute(statement)
    finally:
        await admin.close()


@contextlib.asynccontextmanager
async def own_database(*, owner: bool = False) -> AsyncIterator[str]:
    """The DSN of a new database holding every Postgres migration. With `owner`, a role
    that is no superuser owns the database and runs the migrations, as on a managed
    service, and the DSN is that role's."""
    dsn = os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
    import asyncpg

    if not owner:
        name, target = await create_database(dsn)
    else:
        name = f"loom_it_{uuid.uuid4().hex[:10]}"
        await _admin_execute(
            dsn,
            f"CREATE ROLE \"{name}\" LOGIN PASSWORD '{name}' NOSUPERUSER",
            f'CREATE DATABASE "{name}" OWNER "{name}"',
        )
        parts = urlsplit(with_database(dsn, name))
        host = parts.netloc.rsplit("@", 1)[-1]
        target = urlunsplit(parts._replace(netloc=f"{name}:{name}@{host}"))
    try:

        @contextlib.asynccontextmanager
        async def _connect() -> AsyncIterator[Any]:
            conn = await asyncpg.connect(target)
            try:
                yield conn
            finally:
                await conn.close()

        await pg_migrate.migrate(connect=_connect)
        yield target
    finally:
        await drop_database(dsn, name)
        if owner:
            await _admin_execute(dsn, f'DROP ROLE IF EXISTS "{name}"')


@contextlib.asynccontextmanager
async def own_connection() -> AsyncIterator[Any]:
    """A connection to an `own_database` with the server's JSON codecs, and a temporary
    sequence `seqs` for the commit order a test's heads stamp."""
    import asyncpg

    async with own_database() as dsn:
        conn = await asyncpg.connect(dsn)
        try:
            await pg.init_connection(conn)
            await conn.execute("CREATE TEMP SEQUENCE seqs")
            yield conn
        finally:
            await conn.close()
