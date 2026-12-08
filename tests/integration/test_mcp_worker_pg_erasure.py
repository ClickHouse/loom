"""Check which erasure removes the source worker's Postgres rows (approvals, accounts,
enrollment challenges and reader links): a namespace erasure every row of the namespace,
an owner's deletion the owner's rows in every namespace, and a user erasure none, since
the rows name a sign-in subject and never an end user."""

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


async def _seed(org: str, namespace: str, subjects: tuple[str, ...]) -> None:
    """Through the store writers, as Loom's flow orders them: the collection's approval,
    then for each subject a consumed enrollment (its challenge and account), a pending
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
            origin=origin,
        )
        assert approval == approvals.WorkerApproval(approval.generation, approvals.LIVE, True, True)
        issued_at = await conn.fetchval(
            "SELECT floor(extract(epoch FROM statement_timestamp()))::bigint"
        )
        for subject in subjects:
            account = accounts.AccountKey(org, namespace, subject, worker_id, _PROFILE, uuid4())
            enrolled = accounts.Challenge(account, 1, uuid4(), issued_at, issued_at + 60)
            assert await accounts.issue_challenge(conn, enrolled, origin)
            assert await accounts.consume_challenge(conn, enrolled, resource_space=_REALM)
            pending = accounts.Challenge(
                replace(account, connection_id=uuid4()), 1, uuid4(), issued_at, issued_at + 60
            )
            assert await accounts.issue_challenge(conn, pending, origin)
            link = await readers.set_on(
                conn,
                readers.LinkKey(org, namespace, source_id, subject),
                selection_generation=1,
                connection_id=account.connection_id,
                connection_generation=1,
                expected_link_generation=0,
                origin=origin,
            )
            assert link is not None


# Rows `_seed` writes per subject: two challenges, one account and one reader link.
_PER_SUBJECT = {
    "loom.mcp_worker_enrollment_challenges": 2,
    "loom.mcp_worker_accounts": 1,
    "loom.mcp_worker_source_readers": 1,
}


async def _rows(conn: Connection, org: str, namespace: str, subject: str) -> dict[str, int]:
    """The subject's rows in the namespace, and the namespace's approvals."""
    out: dict[str, int] = {}
    for table in _PER_SUBJECT:
        out[table] = await conn.fetchval(
            f"SELECT count(*) FROM {table} WHERE org = $1 AND namespace = $2 AND subject = $3",
            org,
            namespace,
            subject,
        )
    out["loom.mcp_worker_approvals"] = await conn.fetchval(
        "SELECT count(*) FROM loom.mcp_worker_approvals WHERE org = $1 AND namespace = $2",
        org,
        namespace,
    )
    return out


def _expected(subjects: int, approvals: int) -> dict[str, int]:
    out = {table: subjects * n for table, n in _PER_SUBJECT.items()}
    out["loom.mcp_worker_approvals"] = approvals
    return out


async def _cleanup(conn: Connection, org: str) -> None:
    async with asyncio.timeout(10), conn.transaction():
        for table in _TABLES:
            await conn.execute(f"DELETE FROM {table} WHERE org = $1", org)


def _worker_residue(residue: dict[str, Any]) -> dict[str, Any]:
    return {table: residue[f"pg:{table}"] for table in _TABLES}


@pytest.mark.asyncio
async def test_no_worker_row_names_an_end_user(stores: Connection) -> None:
    org = unique_org("worker-pg-tuple")
    try:
        await _seed(org, "team", ("owner",))
        for table in _TABLES:
            users = await stores.fetch(f"SELECT DISTINCT user_id FROM {table} WHERE org = $1", org)
            assert [r["user_id"] for r in users] == ["-"]
    finally:
        await _cleanup(stores, org)


@pytest.mark.asyncio
async def test_a_user_erasure_by_a_subject_s_string_deletes_no_worker_row(
    stores: Connection,
) -> None:
    """An end user's id that equals a sign-in subject is another principal: the user
    scope neither deletes nor counts the subject's rows."""
    from server.erasure.store import steps_pg

    org = unique_org("worker-pg-erase-user")
    try:
        await _seed(org, "team", ("alice", "bob"))
        await _seed(org, "elsewhere", ("alice",))
        assert await steps_pg.delete_pg_knowledge_by_user(org, "alice") == 0
        assert await _rows(stores, org, "team", "alice") == _expected(1, 1)
        assert await _rows(stores, org, "team", "bob") == _expected(1, 1)
        assert await _rows(stores, org, "elsewhere", "alice") == _expected(1, 1)
        residue = await steps_pg.pg_residue(org, "user_id", "alice")
        assert not {f"pg:{table}" for table in _TABLES} & set(residue)
    finally:
        await _cleanup(stores, org)


@pytest.mark.asyncio
async def test_an_owner_deletion_removes_the_subject_s_rows_in_every_namespace(
    stores: Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the lifecycle call SCIM deletion makes, with an outright revocation
    stubbed for the subject as a deletion leaves it; the collections' approvals and
    another subject's rows stay."""
    from server.auth import revocation
    from server.knowledge.app import connected_accounts

    async def outright(spellings: list[str], **kwargs: object) -> dict[str, int | None]:
        return {s: None for s in spellings if s == "erased"}

    monkeypatch.setattr(revocation, "cutoffs", outright)
    org = unique_org("worker-pg-erase-owner")
    try:
        await _seed(org, "team", ("erased", "kept"))
        await _seed(org, "elsewhere", ("erased", "kept"))
        await connected_accounts.stop_subjects(
            ["erased"], org=org, revoke=False, erase_owner=True, respect_cutoff=True
        )
        for namespace in ("team", "elsewhere"):
            assert await _rows(stores, org, namespace, "erased") == _expected(0, 1)
            assert await _rows(stores, org, namespace, "kept") == _expected(1, 1)
    finally:
        await _cleanup(stores, org)


@pytest.mark.asyncio
async def test_an_owner_deletion_under_a_cutoff_keeps_rows_written_after_it(
    stores: Connection,
) -> None:
    """`before` compares each table's own write time: the rows aged past the cutoff go,
    the ones written since stay."""
    import time

    from server.knowledge.store import pg_mcp_worker_enrollment as accounts

    org = unique_org("worker-pg-erase-cutoff")
    try:
        await _seed(org, "team", ("owner",))
        await _seed(org, "elsewhere", ("owner",))
        async with asyncio.timeout(10), stores.transaction():
            await stores.execute(
                "UPDATE loom.mcp_worker_enrollment_challenges SET issued_at = issued_at - 3600,"
                " expires_at = expires_at - 3600 WHERE org = $1 AND namespace = 'team'",
                org,
            )
            for table in ("loom.mcp_worker_accounts", "loom.mcp_worker_source_readers"):
                await stores.execute(
                    f"UPDATE {table} SET updated_at = updated_at - interval '1 hour'"
                    " WHERE org = $1 AND namespace = 'team'",
                    org,
                )
        removed = await accounts.erase_subject(org, "owner", before=int(time.time()) - 60)
        assert removed == sum(_PER_SUBJECT.values())
        assert await _rows(stores, org, "team", "owner") == _expected(0, 1)
        assert await _rows(stores, org, "elsewhere", "owner") == _expected(1, 1)
    finally:
        await _cleanup(stores, org)


@pytest.mark.asyncio
async def test_a_namespace_erasure_removes_every_worker_row_in_the_namespace(
    stores: Connection,
) -> None:
    from server.erasure.store import steps_pg

    org = unique_org("worker-pg-erase-ns")
    try:
        await _seed(org, "team", ("erased", "kept"))
        await _seed(org, "elsewhere", ("erased", "kept"))
        assert await steps_pg.pg_holds_namespace(org, "team")

        # Two subjects' challenges, accounts and links, and the collection's approval.
        assert await steps_pg.delete_pg_knowledge_by_namespace(org, "team") == 2 * 4 + 1

        for subject in ("erased", "kept"):
            assert await _rows(stores, org, "team", subject) == _expected(0, 0)
            assert await _rows(stores, org, "elsewhere", subject) == _expected(1, 1)
        assert not await steps_pg.pg_holds_namespace(org, "team")
        assert await steps_pg.pg_holds_namespace(org, "elsewhere")
        residue = await steps_pg.pg_residue(org, "namespace", "team")
        assert _worker_residue(residue) == dict.fromkeys(_TABLES, 0)
    finally:
        await _cleanup(stores, org)


def test_the_seeded_tables_are_the_step_s_worker_tables() -> None:
    from server.erasure.store import steps_pg
    from server.knowledge.store import pg_mcp_worker_enrollment as accounts

    assert set(_TABLES) == set(steps_pg._PG_WORKER_METADATA)
    assert set(_PER_SUBJECT) == set(accounts.SUBJECT_TABLES)
