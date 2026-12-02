"""Check that the knowledge erasure step removes the source worker's Postgres rows in its
scope (approvals, accounts, enrollment challenges and reader links) and only those."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest

from tests.integration._resources import unique_org
from tests.integration.test_pg_authority import pg_authority as pg_authority
from tests.integration.test_pg_authority import pg_conn as pg_conn

if TYPE_CHECKING:
    from asyncpg import Connection

_TABLES = (
    "loom.mcp_worker_enrollment_challenges",
    "loom.mcp_worker_accounts",
    "loom.mcp_worker_approvals",
    "loom.mcp_worker_source_readers",
)
_PROFILE, _REALM = "a" * 64, "b" * 64


@pytest.fixture
async def stores(pg_conn: Connection) -> AsyncIterator[Connection]:
    """The Postgres authority, and ClickHouse, which the step reads for document evidence."""
    from server.core import pg
    from server.core.ch import get_client

    ch = get_client()
    await ch.connect()
    try:
        yield pg_conn
    finally:
        await ch.disconnect()
        async with asyncio.timeout(10):
            await pg.close_pool()


async def _seed(org: str, namespace: str, approver: str, users: tuple[str, ...]) -> None:
    """Through the store writers, as Loom's flow orders them: the collection's approval,
    then for each user a consumed enrollment (its challenge and account), a pending
    challenge on a second connection and a reader link. No document is written."""
    from server.knowledge.store import pg_mcp_worker_approvals as approvals
    from server.knowledge.store import pg_mcp_worker_enrollment as accounts
    from server.knowledge.store import pg_mcp_worker_readers as readers

    worker_id, source_id = uuid4(), uuid4()
    origin = accounts.WriteOrigin("pg-erasure", "-", "pg-erasure", "asserted")
    key = approvals.ApprovalKey(org, namespace, worker_id, _PROFILE)
    async with approvals.scope_transaction(key) as conn:
        approval = await approvals.replace_on(
            conn,
            key,
            expected_generation=0,
            modes=approvals.LIVE,
            team_access=True,
            owner=approvals.ApprovalOwner(approver, origin),
        )
        assert approval == approvals.WorkerApproval(approval.generation, approvals.LIVE, True, True)
        issued_at = await conn.fetchval(
            "SELECT floor(extract(epoch FROM statement_timestamp()))::bigint"
        )
        for user in users:
            account = accounts.AccountKey(org, namespace, user, worker_id, _PROFILE, uuid4())
            enrolled = accounts.Challenge(account, 1, uuid4(), issued_at, issued_at + 60)
            assert await accounts.issue_challenge(conn, enrolled, origin)
            assert await accounts.consume_challenge(conn, enrolled, resource_space=_REALM)
            pending = accounts.Challenge(
                replace(account, connection_id=uuid4()), 1, uuid4(), issued_at, issued_at + 60
            )
            assert await accounts.issue_challenge(conn, pending, origin)
            link = await readers.set_on(
                conn,
                readers.LinkKey(org, namespace, source_id, user),
                selection_generation=1,
                connection_id=account.connection_id,
                connection_generation=1,
                expected_link_generation=0,
                origin=origin,
            )
            assert link is not None


# Rows `_seed` writes per collection: two challenges, one account and one reader link per
# user, and the collection's one approval.
def _per_user(table: str) -> int:
    return 2 if table == "loom.mcp_worker_enrollment_challenges" else 1


async def _rows(conn: Connection, org: str, namespace: str, user_id: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for table in _TABLES:
        out[table] = await conn.fetchval(
            f"SELECT count(*) FROM {table} WHERE org = $1 AND namespace = $2 AND user_id = $3",
            org,
            namespace,
            user_id,
        )
    return out


def _expected(users: int, approvals: int) -> dict[str, int]:
    return {
        table: approvals if table == "loom.mcp_worker_approvals" else users * _per_user(table)
        for table in _TABLES
    }


async def _cleanup(conn: Connection, org: str) -> None:
    async with asyncio.timeout(10), conn.transaction():
        for table in _TABLES:
            await conn.execute(f"DELETE FROM {table} WHERE org = $1", org)


def _worker_residue(residue: dict[str, Any]) -> dict[str, Any]:
    return {table: residue[f"pg:{table}"] for table in _TABLES}


@pytest.mark.asyncio
async def test_a_user_erasure_removes_the_user_s_worker_rows_in_every_collection(
    stores: Connection,
) -> None:
    """The erased user holds no document in either collection: the step finds both
    through the worker rows alone, the approval the user wrote in one included."""
    from server.erasure.store import steps_pg

    org = unique_org("worker-pg-erase-user")
    try:
        await _seed(org, "team", "kept", ("erased", "kept"))
        await _seed(org, "elsewhere", "erased", ("erased", "kept"))
        assert (
            await stores.fetchval("SELECT count(*) FROM loom.knowledge_heads WHERE org = $1", org)
            == 0
        )
        assert await _rows(stores, org, "team", "erased") == _expected(1, 0)
        assert await _rows(stores, org, "elsewhere", "erased") == _expected(1, 1)

        # Per collection: two challenges, one account and one link; one approval in all.
        assert await steps_pg.delete_pg_knowledge_by_user(org, "erased") == 2 * 4 + 1

        for namespace in ("team", "elsewhere"):
            assert await _rows(stores, org, namespace, "erased") == dict.fromkeys(_TABLES, 0)
        assert await _rows(stores, org, "team", "kept") == _expected(1, 1)
        assert await _rows(stores, org, "elsewhere", "kept") == _expected(1, 0)
        residue = await steps_pg.pg_residue(org, "user", "erased")
        assert _worker_residue(residue) == dict.fromkeys(_TABLES, 0)
    finally:
        await _cleanup(stores, org)


@pytest.mark.asyncio
async def test_a_namespace_erasure_removes_every_worker_row_in_the_namespace(
    stores: Connection,
) -> None:
    from server.erasure.store import steps_pg

    org = unique_org("worker-pg-erase-ns")
    try:
        await _seed(org, "team", "erased", ("erased", "kept"))
        await _seed(org, "elsewhere", "erased", ("erased", "kept"))
        assert await steps_pg.pg_holds_namespace(org, "team")

        # Two users' challenges, accounts and links, and the collection's approval.
        assert await steps_pg.delete_pg_knowledge_by_namespace(org, "team") == 2 * 4 + 1

        for user in ("erased", "kept"):
            assert await _rows(stores, org, "team", user) == dict.fromkeys(_TABLES, 0)
        assert await _rows(stores, org, "elsewhere", "erased") == _expected(1, 1)
        assert await _rows(stores, org, "elsewhere", "kept") == _expected(1, 0)
        assert not await steps_pg.pg_holds_namespace(org, "team")
        assert await steps_pg.pg_holds_namespace(org, "elsewhere")
        residue = await steps_pg.pg_residue(org, "namespace", "team")
        assert _worker_residue(residue) == dict.fromkeys(_TABLES, 0)
    finally:
        await _cleanup(stores, org)


def test_the_seeded_tables_are_the_step_s_worker_tables() -> None:
    from server.erasure.store import steps_pg

    assert set(_TABLES) == set(steps_pg._PG_WORKER_METADATA)
